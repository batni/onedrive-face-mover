#!/usr/bin/env python3
"""Find one person's photos in a personal OneDrive and move them to another folder.

Face recognition runs on this computer. Photos are held in memory while they are
checked and are never written to disk.
"""
import argparse
import csv
import hashlib
import io
import os
import re
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPE = "Files.ReadWrite offline_access"
KEYRING = "onedrive-face-mover"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff"}
REPORT_FIELDS = ["move", "score", "path", "link", "id"]
UNDO_FIELDS = ["id", "parent_id", "name"]
MODEL = "buffalo_l"
# SHA-256 of the files in the official InsightFace "buffalo_l" release, checked before they are loaded.
MODEL_HASHES = {
    "1k3d68.onnx": "df5c06b8a0c12e422b2ed8947b8869faa4105387f199c477af038aa01f9a45cc",
    "2d106det.onnx": "f001b856447c413801ef5c42091ed0cd516fcd21f2d6b79635b1e733a7109dbf",
    "det_10g.onnx": "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    "genderage.onnx": "4fde69b1c810857b88c64a335084f1c3fe8f01246c9a191b48c7bb756d6652fb",
    "w600k_r50.onnx": "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
}


class GraphError(Exception):
    def __init__(self, response):
        super().__init__(f"OneDrive error {response.status_code}: {response.text[:300]}")
        self.status = response.status_code


class OneDrive:
    def __init__(self, client_id, tenant="consumers", session=None, profile=None):
        self.client_id = client_id
        # Each profile keeps its own sign-in in the keychain.
        self.account = f"{client_id}:{profile}" if profile else client_id
        self.auth = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
        self.http = session or requests.Session()
        self.token = None
        self._refresh_lock = threading.Lock()
        self._pause_until = 0.0  # shared, so throttling slows every download

    # Sign-in (device code flow)

    def _token_request(self, data):
        response = self.http.post(f"{self.auth}/token", data={"client_id": self.client_id, **data}, timeout=30)
        return response.json()

    def _accept(self, body):
        import keyring

        self.token = body["access_token"]
        if "refresh_token" in body:
            keyring.set_password(KEYRING, self.account, body["refresh_token"])

    def sign_in(self):
        import keyring

        saved = keyring.get_password(KEYRING, self.account)
        if saved:
            body = self._token_request({"grant_type": "refresh_token", "refresh_token": saved, "scope": SCOPE})
            if "access_token" in body:
                return self._accept(body)

        code = self.http.post(f"{self.auth}/devicecode",
                              data={"client_id": self.client_id, "scope": SCOPE}, timeout=30).json()
        if "device_code" not in code:
            sys.exit(f"Sign-in failed: {code.get('error_description', code)}")
        print(code["message"], flush=True)

        interval = code.get("interval", 5)
        deadline = time.time() + code.get("expires_in", 900)
        while time.time() < deadline:
            time.sleep(interval)
            body = self._token_request({"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                        "device_code": code["device_code"]})
            if "access_token" in body:
                return self._accept(body)
            if body.get("error") == "slow_down":
                interval += 5
            elif body.get("error") != "authorization_pending":
                sys.exit(f"Sign-in failed: {body.get('error_description', body)}")
        sys.exit("Sign-in timed out.")

    def sign_out(self):
        import keyring

        if keyring.get_password(KEYRING, self.account):
            keyring.delete_password(KEYRING, self.account)

    # Graph requests

    def request(self, method, url, **kwargs):
        if url.startswith("/"):
            url = GRAPH + url
        if not url.startswith(GRAPH + "/"):  # never send the access token anywhere else
            raise ValueError(f"refusing to send credentials to {url[:60]}")
        refreshed = False
        for attempt in range(8):
            time.sleep(max(0.0, self._pause_until - time.time()))
            token = self.token
            response = self.http.request(method, url, headers={"Authorization": f"Bearer {token}"},
                                         timeout=120, **kwargs)
            if response.status_code == 401 and not refreshed:
                refreshed = True
                with self._refresh_lock:
                    if self.token == token:  # not already renewed by another download
                        self.sign_in()
            elif response.status_code in (429, 502, 503, 504):
                wait = int(response.headers.get("Retry-After", min(2 ** attempt, 60)))
                self._pause_until = max(self._pause_until, time.time() + wait)
                if response.status_code == 429:
                    print(f"  OneDrive asked to slow down; waiting {wait}s", flush=True)
            else:
                break
        if response.status_code >= 400:
            raise GraphError(response)
        return response

    @staticmethod
    def _by_path(path):
        path = path.strip("/")
        return f"/me/drive/root:/{quote(path)}" if path else "/me/drive/root"

    def folder(self, path):
        item = self.request("GET", self._by_path(path)).json()
        if "folder" not in item:
            sys.exit(f"Not a folder: {path}")
        return item

    def ensure_folder(self, path):
        """Return the folder at path, creating any missing part of it."""
        parts = [p for p in path.split("/") if p]
        item = self.folder("")
        for depth, name in enumerate(parts):
            current = "/".join(parts[:depth + 1])
            try:
                item = self.folder(current)
            except GraphError as error:
                if error.status != 404:
                    raise
                item = self.request("POST", f"/me/drive/items/{item['id']}/children", json={
                    "name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"}).json()
        return item

    def images(self, folder_id, prefix=""):
        """Yield (path, item) for every image below a folder, one folder at a time."""
        subfolders = []
        url = f"/me/drive/items/{folder_id}/children?$top=200&$select=id,name,folder,file,webUrl"
        while url:
            page = self.request("GET", url).json()
            for item in page.get("value", []):
                path = f"{prefix}/{item['name']}"
                if "folder" in item:
                    subfolders.append((item["id"], path))
                elif "file" in item and Path(item["name"]).suffix.lower() in IMAGE_EXTENSIONS:
                    yield path, item
            url = page.get("@odata.nextLink")
        for subfolder_id, path in subfolders:
            yield from self.images(subfolder_id, path)

    def picture(self, item_id):
        """Return a large JPEG rendering of a photo (works for HEIC too)."""
        try:
            return self.request("GET", f"/me/drive/items/{quote(item_id, safe='!')}/thumbnails/0/c1600x1600/content").content
        except GraphError as error:
            if error.status != 404:
                raise
            return self.request("GET", f"/me/drive/items/{quote(item_id, safe='!')}/content").content

    def read_file(self, path):
        """Return a file's contents, or None if it does not exist."""
        try:
            item = self.request("GET", self._by_path(path)).json()
        except GraphError as error:
            if error.status != 404:
                raise
            return None
        return self.request("GET", f"/me/drive/items/{quote(item['id'], safe='!')}/content").content

    def write_file(self, folder, name, data):
        """Create or replace a small file, creating the folder if needed."""
        folder_id = quote(self.ensure_folder(folder)["id"], safe="!")
        self.request("PUT", f"/me/drive/items/{folder_id}:/{quote(name)}:/content", data=data)

    def item(self, item_id):
        return self.request("GET", f"/me/drive/items/{quote(item_id, safe='!')}?$select=id,name,parentReference").json()

    def move(self, item_id, parent_id, name):
        """Move an item on the server. Renames it if the name is already taken."""
        url = f"/me/drive/items/{quote(item_id, safe='!')}"
        body = {"parentReference": {"id": parent_id}, "name": name}
        try:
            self.request("PATCH", url, json=body)
        except GraphError as error:
            if error.status != 409:
                raise
            stem, suffix = os.path.splitext(name)
            self.request("PATCH", url, json={**body, "name": f"{stem} ({item_id[-6:]}){suffix}"})


def verify_model(folder, expected=MODEL_HASHES):
    """Stop unless the model folder holds exactly the expected files."""
    found = {}
    for file in Path(folder).glob("*.onnx"):
        digest = hashlib.sha256()
        with open(file, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        found[file.name] = digest.hexdigest()
    if found != expected:
        sys.exit(f"The face model in {folder} does not match the official release. "
                 "Delete that folder and run again.")


class FaceEngine:
    def __init__(self):
        from insightface.app import FaceAnalysis
        from insightface.utils.storage import ensure_available

        verify_model(ensure_available("models", MODEL))
        self.app = FaceAnalysis(name=MODEL, allowed_modules=["detection", "recognition"],
                                providers=["CPUExecutionProvider"])
        self.app.prepare(ctx_id=-1, det_size=(640, 640))

    @staticmethod
    def decode(data):
        import cv2
        import numpy as np

        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

    def faces(self, image):
        """Return the faces in an image, largest first."""
        def area(face):
            left, top, right, bottom = face.bbox
            return (right - left) * (bottom - top)

        return sorted(self.app.get(image), key=area, reverse=True)

    def embeddings(self, image):
        return [face.normed_embedding for face in self.faces(image)]


def best_score(references, embeddings):
    """Highest cosine similarity between any reference face and any face in a photo."""
    return max((float(ref @ face) for ref in references for face in embeddings), default=0.0)


def decide(score, threshold, maybe):
    """'yes' will be moved, 'no' is listed for a manual look, None is not listed."""
    if score >= threshold:
        return "yes"
    return "no" if score >= maybe else None


def is_inside(path, parent):
    path, parent = path.strip("/").lower(), parent.strip("/").lower()
    return parent == "" or path == parent or path.startswith(parent + "/")


def spreadsheet_safe(text):
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def local_photos(folder):
    """Yield (name, contents) for the photos in a folder on this computer."""
    for file in sorted(Path(folder).iterdir()):
        if file.suffix.lower() in IMAGE_EXTENSIONS:
            yield file.name, file.read_bytes()


def onedrive_photos(drive, folder):
    """Yield (name, contents) for the photos in a OneDrive folder, without saving them."""
    for path, item in drive.images(drive.folder(folder)["id"], folder.strip("/")):
        yield path, drive.picture(item["id"])


def load_references(engine, photos):
    references = []
    for name, data in photos:
        image = engine.decode(data)
        faces = [] if image is None else engine.faces(image)
        if not faces:
            print(f"  no usable face in {name}, skipped")
            continue
        if len(faces) > 1:
            print(f"  {name} has {len(faces)} faces; using the largest. Crop it if that is the wrong person.")
        references.append(faces[0].normed_embedding)
    if not references:
        sys.exit("No reference faces found. Use clear photos of the person.")
    return references


def apply_review(report, reviewed, unlisted=None):
    """Copy the 'move' choices from a reviewed copy of the report onto the local one.

    Only the 'move' column is taken, and only for photos the scan itself listed, so editing the
    shared copy can never make the tool touch any other file. Rows missing from the reviewed copy
    keep their value, or become `unlisted` if that is given.
    """
    reader = csv.DictReader(io.StringIO(reviewed.decode("utf-8-sig", errors="replace")))
    if not {"id", "move"} <= set(reader.fieldnames or []):
        sys.exit("The reviewed list has no 'move' and 'id' columns. Save it as a comma-separated CSV.")
    choices = {row["id"]: (row["move"] or "").strip().lower() for row in reader}
    rows = read_rows(report)
    for row in rows:
        row["move"] = choices.get(row["id"], unlisted or row["move"])
    with open(report, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return rows


def progress_file(report):
    return f"{report}.done"


def resume_state(report, restart=False):
    """Return the IDs already checked. A missing report means start again."""
    done = progress_file(report)
    if restart or not os.path.exists(report):
        for file in (report, done):
            if os.path.exists(file):
                os.remove(file)
        return set()
    checked = {row["id"] for row in read_rows(report)}
    if os.path.exists(done):
        checked.update(Path(done).read_text(encoding="utf-8").split())
    return checked


def fetch_ahead(drive, photos, workers):
    """Download several photos at once, yielding (path, item, download) in the original order."""
    pool = ThreadPoolExecutor(max_workers=workers)
    waiting = deque()
    try:
        for path, item in photos:
            waiting.append((path, item, pool.submit(drive.picture, item["id"])))
            if len(waiting) >= workers * 2:  # limits how many photos sit in memory
                yield waiting.popleft()
        while waiting:
            yield waiting.popleft()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def unchecked(drive, folders, done):
    queued = set()
    for folder in folders:
        for path, item in drive.images(drive.folder(folder)["id"], folder.strip("/")):
            if item["id"] not in done and item["id"] not in queued:
                queued.add(item["id"])
                yield path, item


def learn(drive, engine, originals, folders, threshold, workers=8):
    """Return extra example faces from photos already set aside.

    Only a face that matches one of the original references is kept, so other people in a group
    photo are not learned, and learned faces are never used to accept further learned faces.
    """
    learned = []
    for folder in folders:
        try:
            folder_id = drive.folder(folder)["id"]
        except GraphError as error:
            if error.status != 404:
                raise
            print(f"Nothing to learn yet: there is no folder '{folder}'.")
            continue
        for path, _, download in fetch_ahead(drive, drive.images(folder_id, folder.strip("/")), workers):
            try:
                image = engine.decode(download.result())
                if image is None:
                    raise ValueError("could not read image")
                faces = engine.embeddings(image)
            except (GraphError, ValueError, requests.RequestException) as error:
                print(f"  could not learn from {path}: {error}")
                continue
            if faces:
                closest = max(faces, key=lambda face: best_score(originals, [face]))
                if best_score(originals, [closest]) >= threshold:
                    learned.append(closest)
    return learned


def scan(drive, engine, references, folders, report, threshold, maybe, restart=False, workers=8):
    """Check photos folder by folder, saving after each one so a stopped scan can resume."""
    done = resume_state(report, restart)
    if done:
        print(f"Resuming: {len(done)} photos were already checked.")
    else:
        with open(report, "w", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, fieldnames=REPORT_FIELDS).writeheader()
    # A spreadsheet editor may save without a final newline.
    needs_newline = not Path(report).read_bytes().endswith(b"\n")
    checked = listed = failed = 0
    current = None
    started = time.time()
    with open(report, "a", newline="", encoding="utf-8") as handle, \
            open(progress_file(report), "a", encoding="utf-8") as progress:
        if needs_newline:
            handle.write("\n")
        writer = csv.DictWriter(handle, fieldnames=REPORT_FIELDS)
        for path, item, download in fetch_ahead(drive, unchecked(drive, folders, done), workers):
            if path.rpartition("/")[0] != current:
                current = path.rpartition("/")[0]
                print(f"Folder: {current or '/'}", flush=True)
            try:
                image = engine.decode(download.result())
                if image is None:
                    raise ValueError("could not read image")
                score = best_score(references, engine.embeddings(image))
            except (GraphError, ValueError, requests.RequestException) as error:
                failed += 1
                print(f"  could not check {path}: {error}")
                continue
            checked += 1
            answer = decide(score, threshold, maybe)
            if answer:
                listed += 1
                writer.writerow({"move": answer, "score": f"{score:.3f}", "path": spreadsheet_safe(path),
                                 "link": item.get("webUrl", ""), "id": item["id"]})
                handle.flush()
            progress.write(item["id"] + "\n")
            progress.flush()
            if checked % 25 == 0:
                rate = checked / (time.time() - started)
                print(f"  checked {checked}, listed {listed}, {rate:.1f} photos a second", flush=True)
    return checked, listed, failed


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def folder_of(item):
    """The item's folder, relative to the top of the drive, such as 'Pics/Trip'."""
    return unquote(item["parentReference"]["path"].partition(":")[2]).strip("/")


def move_listed(drive, rows, destination, undo_log):
    """Move the rows marked 'yes' into destination, keeping their folders, and record where each came from."""
    destination = destination.strip("/")
    drive.ensure_folder(destination)
    targets = {}
    new_log = not os.path.exists(undo_log)
    moved = failed = 0
    with open(undo_log, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=UNDO_FIELDS)
        if new_log:
            writer.writeheader()
        for row in rows:
            if row["move"].strip().lower() != "yes":
                continue
            try:
                item = drive.item(row["id"])
                parent = item["parentReference"]["id"]
                source = folder_of(item)
                if is_inside(source, destination):
                    continue
                path = f"{destination}/{source}".rstrip("/")
                if path not in targets:
                    targets[path] = drive.ensure_folder(path)["id"]
                writer.writerow({"id": item["id"], "parent_id": parent, "name": item["name"]})
                handle.flush()
                drive.move(item["id"], targets[path], item["name"])
                moved += 1
            except GraphError as error:
                failed += 1
                print(f"  could not move {row.get('path', row['id'])}: {error}")
    return moved, failed


def undo(drive, rows):
    restored = failed = 0
    for row in reversed(rows):
        try:
            drive.move(row["id"], row["parent_id"], row["name"])
            restored += 1
        except GraphError as error:
            failed += 1
            print(f"  could not restore {row['name']}: {error}")
    return restored, failed


def profile_name(text):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise argparse.ArgumentTypeError("use letters, numbers, '-' or '_'")
    return text


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--client-id", default=os.environ.get("ONEDRIVE_CLIENT_ID"),
                        help="Microsoft app (client) ID, or set ONEDRIVE_CLIENT_ID")
    parser.add_argument("--tenant", default="consumers", help="default: consumers (personal accounts)")
    commands = parser.add_subparsers(dest="command", required=True)
    person = argparse.ArgumentParser(add_help=False)
    person.add_argument("--profile", type=profile_name,
                        help="keep a separate sign-in and reports, for example one per friend")

    commands.add_parser("sign-in", parents=[person], help="sign in and save it, without doing anything else")

    find = commands.add_parser("scan", parents=[person], help="list matching photos in a report; moves nothing")
    source = find.add_mutually_exclusive_group(required=True)
    source.add_argument("--faces", help="folder on this computer with photos of the person")
    source.add_argument("--faces-from", help="OneDrive folder with photos of the person")
    find.add_argument("--folder", required=True, action="append", help="OneDrive folder to search (repeatable)")
    find.add_argument("--share", metavar="FOLDER", help="put the report in this OneDrive folder for review")
    find.add_argument("--learn-from", action="append", default=[], metavar="FOLDER",
                      help="OneDrive folder of photos already set aside, used as extra examples (repeatable)")
    find.add_argument("--report", help="default matches.csv")
    find.add_argument("--workers", type=int, default=8, choices=range(1, 17), metavar="1-16",
                      help="photos to download at once (default 8)")
    find.add_argument("--restart", action="store_true", help="forget saved progress and check everything again")
    find.add_argument("--threshold", type=float, default=0.45, help="similarity to mark 'yes' (default 0.45)")
    find.add_argument("--maybe", type=float, default=0.35, help="similarity to list for review (default 0.35)")

    move = commands.add_parser("move", parents=[person], help="move the photos marked 'yes' in the report")
    move.add_argument("--report", help="default matches.csv")
    move.add_argument("--share", metavar="FOLDER", help="use the choices in the reviewed report in this folder")
    move.add_argument("--to", required=True, help="destination OneDrive folder; source folders are recreated inside it")
    move.add_argument("--not-inside", action="append", default=[], help="refuse a destination inside this folder")
    move.add_argument("--undo-log", help="default moved.csv")
    move.add_argument("--yes", action="store_true", help="do not ask for confirmation")

    back = commands.add_parser("undo", parents=[person], help="put moved photos back")
    back.add_argument("--undo-log", help="default moved.csv")

    commands.add_parser("sign-out", parents=[person], help="forget the saved sign-in")

    args = parser.parse_args(argv)
    if not args.client_id:
        parser.error("set --client-id or ONEDRIVE_CLIENT_ID (see README)")
    folder = Path("profiles", args.profile) if args.profile else Path()
    for name, default in (("report", "matches.csv"), ("undo_log", "moved.csv")):
        if getattr(args, name, "") is None:
            setattr(args, name, str(folder / default))
    return args


def run_scan(drive, args):
    for folder in args.folder:
        if args.faces_from and is_inside(args.faces_from, folder):
            sys.exit(f"Keep the example photos outside '{folder}', or they would be moved too.")
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    engine = FaceEngine()
    if args.faces:
        references = load_references(engine, local_photos(args.faces))
        drive.sign_in()
    else:
        drive.sign_in()
        references = load_references(engine, onedrive_photos(drive, args.faces_from))
    print(f"Using {len(references)} reference face(s).")

    name = os.path.basename(args.report)
    shared = drive.read_file(f"{args.share}/{name}") if args.share else None
    if shared and os.path.exists(args.report) and not args.restart:
        apply_review(args.report, shared)  # keep choices already made
    try:
        if args.learn_from:
            extra = learn(drive, engine, references, args.learn_from, args.threshold, args.workers)
            print(f"Learned {len(extra)} more example face(s).")
            references = references + extra
        checked, listed, failed = scan(drive, engine, references, args.folder, args.report,
                                       args.threshold, args.maybe, args.restart, args.workers)
    except KeyboardInterrupt:
        sys.exit("\nStopped. Progress is saved; run the same command to carry on.")
    print(f"Checked {checked} photos, listed {listed}, could not check {failed}.")
    if args.share:
        drive.write_file(args.share, name, Path(args.report).read_bytes())
        print(f"Put {name} in the OneDrive folder '{args.share}'. After it is reviewed, run move with --share.")
    else:
        print(f"Review {args.report}, set the 'move' column to yes or no, then run: move --to <folder>")


def run_move(drive, args):
    for folder in args.not_inside:
        if is_inside(args.to, folder):
            sys.exit(f"Destination '{args.to}' is inside '{folder}'. Choose a folder outside it.")
    if args.share:
        drive.sign_in()
        name = os.path.basename(args.report)
        shared = drive.read_file(f"{args.share}/{name}")
        if shared is None:
            sys.exit(f"There is no {name} in '{args.share}'.")
        rows = apply_review(args.report, shared, unlisted="no")
    else:
        rows = read_rows(args.report)
    chosen = [row for row in rows if row["move"].strip().lower() == "yes"]
    if not chosen:
        sys.exit("Nothing is marked 'yes' in the report.")
    if not args.yes and input(f"Move {len(chosen)} photo(s) to '{args.to}'? Type yes: ").strip() != "yes":
        sys.exit("Nothing moved.")
    if not args.share:
        drive.sign_in()
    moved, failed = move_listed(drive, rows, args.to, args.undo_log)
    print(f"Moved {moved}, failed {failed}. To reverse this: undo --undo-log {args.undo_log}")


def main(argv=None):
    args = parse_args(argv)
    os.umask(0o077)  # reports and logs are readable by you only
    drive = OneDrive(args.client_id, args.tenant, profile=args.profile)

    if args.command == "sign-in":
        drive.sign_in()
        print("Signed in.")
    elif args.command == "sign-out":
        drive.sign_out()
        print("Signed out.")
    elif args.command == "scan":
        run_scan(drive, args)
    elif args.command == "move":
        run_move(drive, args)
    else:
        rows = read_rows(args.undo_log)
        drive.sign_in()
        restored, failed = undo(drive, rows)
        print(f"Restored {restored}, failed {failed}.")
        if not failed:
            os.remove(args.undo_log)


if __name__ == "__main__":
    main()
