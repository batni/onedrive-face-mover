"""Tests. OneDrive is faked in memory; nothing here touches a real account.

The face test uses the sample group photo that ships with InsightFace and is
skipped unless RUN_MODEL_TESTS=1, because it downloads the model on first use.
"""
import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote, unquote

import face_mover as fm


class Response:
    def __init__(self, status, body=None, content=b""):
        self.status_code, self._body, self.content = status, body, content
        self.headers, self.text = {}, str(body)

    def json(self):
        return self._body


class FakeDrive:
    """Just enough of Microsoft Graph for the calls the tool makes."""

    def __init__(self):
        self.items = {"root": {"name": "root", "parent": None, "folder": True}}

    def add(self, item_id, name, parent, folder=False, data=b""):
        self.items[item_id] = {"name": name, "parent": parent, "folder": folder, "data": data}

    def children(self, parent):
        return [i for i, v in self.items.items() if v["parent"] == parent]

    def view(self, item_id):
        item = self.items[item_id]
        kind = "folder" if item["folder"] else "file"
        return {"id": item_id, "name": item["name"], kind: {}, "webUrl": f"https://example/{item_id}",
                "parentReference": {"id": item["parent"], "path": "/drive/root:" + self.path(item["parent"])}}

    def path(self, item_id):
        if item_id in (None, "root"):
            return ""
        item = self.items[item_id]
        return self.path(item["parent"]) + "/" + quote(item["name"])

    def request(self, method, url, headers=None, timeout=None, json=None, data=None):
        path = url.replace(fm.GRAPH, "").split("?")[0]
        if path.startswith("/me/drive/root"):
            current = "root"
            for part in filter(None, unquote(path[len("/me/drive/root"):].lstrip(":/")).split("/")):
                match = [i for i in self.children(current) if self.items[i]["name"] == part]
                if not match:
                    return Response(404)
                current = match[0]
            return Response(200, self.view(current))
        item_id, _, rest = path[len("/me/drive/items/"):].partition("/")
        item_id = unquote(item_id)
        if method == "PUT":
            folder, name = item_id.rstrip(":"), unquote(rest.split(":")[0])
            self.add(f"{folder}>{name}", name, folder, data=data)
            return Response(201, self.view(f"{folder}>{name}"))
        if method == "PATCH":
            parent, name = json["parentReference"]["id"], json["name"]
            if any(self.items[i]["name"] == name for i in self.children(parent) if i != item_id):
                return Response(409)
            self.items[item_id].update(parent=parent, name=name)
            return Response(200, self.view(item_id))
        if method == "POST":
            new_id = f"{item_id}>{json['name']}"
            self.add(new_id, json["name"], item_id, folder=True)
            return Response(201, self.view(new_id))
        if rest == "children":
            return Response(200, {"value": [self.view(i) for i in self.children(item_id)]})
        if rest:
            return Response(200, content=self.items[item_id]["data"])
        return Response(200, self.view(item_id))


class FakeEngine:
    """Each 'photo' is the text of its similarity score."""

    def decode(self, data):
        return data

    def embeddings(self, image):
        import numpy as np

        return [np.array([float(image)])]


def sample_drive():
    fake = FakeDrive()
    fake.add("pics", "Pics", "root", folder=True)
    fake.add("trip", "Trip", "pics", folder=True)
    fake.add("aaaaaa", "one.jpg", "pics", data=b"0.9")
    fake.add("bbbbbb", "two.HEIC", "trip", data=b"0.4")
    fake.add("cccccc", "three.jpg", "pics", data=b"0.1")
    fake.add("dddddd", "notes.txt", "pics", data=b"0.9")
    drive = fm.OneDrive("client", session=fake)
    drive.token = "token"
    return fake, drive


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.report = os.path.join(self.directory.name, "matches.csv")
        self.log = os.path.join(self.directory.name, "moved.csv")

    def scan(self, drive):
        import numpy as np

        return fm.scan(drive, FakeEngine(), [np.array([1.0])], ["Pics"], self.report, 0.45, 0.35)

    def test_scan_lists_matches_and_maybes_and_changes_nothing(self):
        fake, drive = sample_drive()
        before = {i: dict(v) for i, v in fake.items.items()}
        self.assertEqual(self.scan(drive), (3, 2, 0))
        rows = {row["id"]: row for row in fm.read_rows(self.report)}
        self.assertEqual(rows["aaaaaa"]["move"], "yes")
        self.assertEqual(rows["bbbbbb"]["move"], "no")
        self.assertEqual(rows["bbbbbb"]["path"], "Pics/Trip/two.HEIC")
        self.assertEqual(fake.items, before)

    def test_stopped_scan_resumes_and_keeps_edits(self):
        import numpy as np

        fake, drive = sample_drive()

        class Stops(FakeEngine):
            def decode(self, data):
                if data == b"0.4":  # the photo in the subfolder, checked last
                    raise KeyboardInterrupt
                return data

        with self.assertRaises(KeyboardInterrupt):
            fm.scan(drive, Stops(), [np.array([1.0])], ["Pics"], self.report, 0.45, 0.35)
        edited = Path(self.report).read_text().replace("yes,", "no,").rstrip()
        Path(self.report).write_text(edited)

        self.assertEqual(self.scan(drive), (1, 1, 0))
        rows = fm.read_rows(self.report)
        self.assertEqual([(r["id"], r["move"]) for r in rows], [("aaaaaa", "no"), ("bbbbbb", "no")])
        self.assertEqual(self.scan(drive), (0, 0, 0))

    def test_downloads_run_together_and_results_stay_in_order(self):
        fake, drive = sample_drive()
        together = threading.Barrier(3, timeout=5)  # fails unless all three are in flight at once
        picture = drive.picture

        def slow(item_id):
            together.wait()
            time.sleep(0.05 if item_id == "aaaaaa" else 0)  # first finishes last
            return picture(item_id)

        drive.picture = slow
        self.assertEqual(self.scan(drive), (3, 2, 0))
        self.assertEqual([r["id"] for r in fm.read_rows(self.report)], ["aaaaaa", "bbbbbb"])

    def test_waits_and_retries_when_throttled(self):
        fake, drive = sample_drive()
        real, calls = fake.request, []

        def throttle_once(method, url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                response = Response(429)
                response.headers = {"Retry-After": "0"}
                return response
            return real(method, url, **kwargs)

        fake.request = throttle_once
        self.assertEqual(drive.folder("Pics")["id"], "pics")
        self.assertEqual(len(calls), 2)

    def test_review_in_onedrive_changes_only_the_move_column(self):
        fake, drive = sample_drive()
        self.scan(drive)
        drive.write_file("FaceMover", "matches.csv", Path(self.report).read_bytes())
        self.assertEqual(fake.path("root>FaceMover"), "/FaceMover")
        edited = ("move,id\n" "no,aaaaaa\n" "yes,cccccc\n").encode()  # cccccc was never listed
        drive.write_file("FaceMover", "matches.csv", edited)
        rows = fm.apply_review(self.report, drive.read_file("FaceMover/matches.csv"), unlisted="no")
        self.assertEqual([(r["id"], r["move"]) for r in rows], [("aaaaaa", "no"), ("bbbbbb", "no")])
        self.assertIsNone(drive.read_file("FaceMover/nothing.csv"))

    def test_a_badly_saved_review_is_refused(self):
        fake, drive = sample_drive()
        self.scan(drive)
        with self.assertRaises(SystemExit):
            fm.apply_review(self.report, b"move;id\nyes;aaaaaa\n")

    def test_profiles_keep_sign_ins_and_reports_apart(self):
        base = ["--client-id", "app", "scan", "--faces-from", "FaceMover/faces", "--folder", "Pictures"]
        mine, friend = fm.parse_args(base), fm.parse_args(base + ["--profile", "friend1"])
        self.assertEqual(mine.report, "matches.csv")
        self.assertEqual(friend.report, os.path.join("profiles", "friend1", "matches.csv"))
        self.assertEqual(fm.OneDrive("app").account, "app")
        self.assertEqual(fm.OneDrive("app", profile="friend1").account, "app:friend1")
        with self.assertRaises(SystemExit):
            fm.parse_args(base + ["--profile", "../x"])

    def test_learns_only_faces_close_to_the_originals(self):
        import numpy as np

        fake, drive = sample_drive()
        fake.add("arch", "Archive", "root", folder=True)
        fake.add("group1", "group.jpg", "arch", data=b"group")
        fake.add("other1", "other.jpg", "arch", data=b"other")
        near, friend, chain = np.array([0.6, 0.8]), np.array([0.0, 1.0]), np.array([0.2, 0.98])

        class Faces(FakeEngine):
            def embeddings(self, image):
                return [friend, near] if image == b"group" else [chain]

        learned = fm.learn(drive, Faces(), [np.array([1.0, 0.0])], ["Archive", "Missing"], 0.45)
        # "chain" resembles the learned face but not the original, so it is left out.
        self.assertEqual([list(face) for face in learned], [list(near)])

    def test_token_is_only_sent_to_microsoft_graph(self):
        fake, drive = sample_drive()
        for url in ("https://example.com/next", "http://graph.microsoft.com/v1.0/me",
                    "https://graph.microsoft.com.example.com/v1.0/me"):
            with self.assertRaises(ValueError):
                drive.request("GET", url)

    def test_changed_model_file_is_refused(self):
        model = Path(self.directory.name) / "model"
        model.mkdir()
        (model / "a.onnx").write_bytes(b"good")
        expected = {"a.onnx": hashlib.sha256(b"good").hexdigest()}
        fm.verify_model(model, expected)
        (model / "a.onnx").write_bytes(b"tampered")
        with self.assertRaises(SystemExit):
            fm.verify_model(model, expected)

    def test_deleting_the_report_starts_again(self):
        fake, drive = sample_drive()
        self.scan(drive)
        os.remove(self.report)
        self.assertEqual(self.scan(drive), (3, 2, 0))

    def test_move_takes_only_yes_rows_and_undo_restores_them(self):
        fake, drive = sample_drive()
        self.scan(drive)
        self.assertEqual(fm.move_listed(drive, fm.read_rows(self.report), "Archive/Private", self.log), (1, 0))
        self.assertEqual(fake.path("aaaaaa"), "/Archive/Private/Pics/one.jpg")
        self.assertEqual(fake.items["bbbbbb"]["parent"], "trip")
        self.assertEqual(fm.undo(drive, fm.read_rows(self.log)), (1, 0))
        self.assertEqual(fake.items["aaaaaa"]["parent"], "pics")

    def test_move_keeps_subfolders_and_is_safe_to_repeat(self):
        fake, drive = sample_drive()
        fake.add("ffffff", "four five.jpg", "trip", data=b"0.9")
        self.scan(drive)
        rows = fm.read_rows(self.report)
        self.assertEqual(fm.move_listed(drive, rows, "Archive", self.log), (2, 0))
        self.assertEqual(fake.path("aaaaaa"), "/Archive/Pics/one.jpg")
        self.assertEqual(fake.path("ffffff"), "/Archive/Pics/Trip/four%20five.jpg")
        self.assertEqual(fm.move_listed(drive, rows, "Archive", self.log), (0, 0))
        fm.undo(drive, fm.read_rows(self.log))
        self.assertEqual(fake.items["ffffff"]["parent"], "trip")

    def test_name_clash_renames_and_undo_restores_the_name(self):
        fake, drive = sample_drive()
        fake.add("private", "Private", "root", folder=True)
        fake.add("oldpics", "Pics", "private", folder=True)
        fake.add("eeeeee", "one.jpg", "oldpics")
        self.scan(drive)
        fm.move_listed(drive, fm.read_rows(self.report), "Private", self.log)
        self.assertEqual(fake.items["aaaaaa"]["name"], "one (aaaaaa).jpg")
        fm.undo(drive, fm.read_rows(self.log))
        self.assertEqual((fake.items["aaaaaa"]["name"], fake.items["aaaaaa"]["parent"]), ("one.jpg", "pics"))

    def test_destination_inside_source_is_detected(self):
        self.assertTrue(fm.is_inside("pics/Hidden", "Pics"))
        self.assertTrue(fm.is_inside("/Pics/", "Pics"))
        self.assertFalse(fm.is_inside("PicsOld", "Pics"))


@unittest.skipUnless(os.environ.get("RUN_MODEL_TESTS") == "1", "set RUN_MODEL_TESTS=1")
class ModelTest(unittest.TestCase):
    def test_finds_the_same_face_and_not_the_others(self):
        from insightface.data import get_image

        engine = fm.FaceEngine()
        group = get_image("t1")
        faces = engine.faces(group)
        self.assertGreater(len(faces), 1)
        left, top, right, bottom = (int(v) for v in faces[0].bbox)
        pad = (right - left) // 2
        crop = group[max(top - pad, 0):bottom + pad, max(left - pad, 0):right + pad]
        reference = [engine.faces(crop)[0].normed_embedding]
        self.assertGreater(fm.best_score(reference, [faces[0].normed_embedding]), 0.8)
        others = fm.best_score(reference, [f.normed_embedding for f in faces[1:]])
        self.assertLess(others, 0.35)


if __name__ == "__main__":
    unittest.main()
