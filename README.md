# onedrive-face-mover

Find one person's photos in your personal OneDrive and move them to another folder.

- Face recognition runs **on your computer** (InsightFace). No photo or face data is sent to any other service.
- Photos are held in memory while they are checked. **No copies are written to disk.**
- `scan` only writes a report. Nothing moves until you review it and run `move`.
- Moves happen inside OneDrive (nothing is re-uploaded), and `undo` puts them back.

![How it works](docs/architecture.svg)

## How it works

1. Each face in your example photos is turned into a list of 512 numbers, a kind of fingerprint.
2. The scan walks your OneDrive folder by folder and downloads a preview of each photo into memory.
3. Every face in a preview gets the same kind of fingerprint and is compared with your examples.
   The closest comparison is the photo's score, so group photos are covered.
4. The score decides what happens. It measures likeness; it is not a percentage of certainty.

| Score | In the report | On `move` |
|---|---|---|
| 0.45 or higher | `yes` | moved |
| 0.35 to 0.45 | `no` (a possible match) | stays unless you change it to `yes` |
| below 0.35, or no face | not listed | stays |

The model is already trained. Your photos do not change it.

## Setup

Needs Python 3.10 to 3.13 and about 300 MB for the face model, downloaded on first run.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Register your own Microsoft app (free, once)

1. Open <https://entra.microsoft.com> and go to **App registrations > New registration**.
2. Supported account types: **Personal Microsoft accounts only**.
3. Under **Authentication**, turn on **Allow public client flows**.
4. Copy the **Application (client) ID**:

```bash
export ONEDRIVE_CLIENT_ID=your-client-id
```

The first run asks you to sign in with a code and to allow `Files.ReadWrite`, which is needed to move files.
The sign-in is kept in your system keychain; `python face_mover.py sign-out` removes it.

## Use

1. Put a few clear photos of the person in a local folder, for example `faces/` (JPEG or PNG, different angles and years, ideally only them in each).
2. Scan. Repeat `--folder` to search several folders; subfolders are included.

```bash
python face_mover.py scan --faces faces --folder Pictures
```

The scan goes one folder at a time and saves after every photo. Stop it with Ctrl+C whenever you like;
running the same command again carries on where it left off, keeping your edits to the report. It also
picks up photos added since. After changing the reference photos or thresholds, add `--restart` to check
everything again (this replaces the report).

3. Open `matches.csv`. `yes` rows are confident matches; `no` rows are possible ones. Each has a link to view the photo in OneDrive. Change the `move` column as needed.
4. Move them. Their folders are recreated inside the destination, so `Pictures/Trip/a.jpg` becomes
   `Set aside/Pictures/Trip/a.jpg`. `--not-inside` stops you choosing a destination that is still within the folder you are cleaning.

```bash
python face_mover.py move --to "Set aside" --not-inside Pictures
```

5. Changed your mind?

```bash
python face_mover.py undo
```

`matches.csv` and `moved.csv` contain your file names and links. Keep them private and delete them when done.

## After the first move

**Learning from what you moved:** add `--learn-from "Set aside" --restart` to a later scan. Faces there that
match your original photos become extra examples, which can find other years or angles. Nothing is saved
and the model is not retrained. A wrongly approved photo can pull in more of the wrong person, so review
the report each time.

## Running it for friends

You can run it for someone else without them installing anything: they put example photos in their OneDrive,
sign in once with a code, and review the match list there. See [docs/FRIENDS.md](docs/FRIENDS.md).

## Limits

- Face matching makes mistakes. Side views, blur, small faces in group shots and large age gaps can be missed, and look-alikes can match. Review the report.
- Photos where no face is visible are never matched. Videos are not checked.
- Tune with `--threshold` (higher is stricter, default 0.45) and `--maybe` (default 0.35).
- A large library takes hours, so keep the computer awake (on a Mac, put `caffeinate -i` before the command). Eight photos are downloaded at once (`--workers`, 1 to 16); if OneDrive
  asks it to slow down, every download waits. The scan prints its speed as it goes.
- **How long it takes:** in one run on an Apple M5 Pro, scanning ran at about 3.5-4.3 photos a second with
  `--workers 16`. Moving 3,158 matches took just under 3 hours (about 18 a minute), because photos move one at a
  time. Your speed will depend on your computer, connection and OneDrive's limits.
- Work or school accounts are not tested.

## Tests

```bash
python -m unittest
RUN_MODEL_TESTS=1 python -m unittest   # also runs the real face model
```

## Security

- The only services contacted are Microsoft sign-in and Microsoft Graph, plus GitHub once to download the model.
- The model files are checked against known SHA-256 hashes before they are loaded.
- The access token is only sent to Microsoft Graph. The sign-in is stored in your system keychain.
- Reports and undo logs are created readable by you only, and are ignored by git.
- The tool asks for `Files.ReadWrite`, which covers **all** your OneDrive files, not just photos. Run
  `sign-out` when you are done, and remove the app at <https://account.live.com/consent/Manage> to revoke it.
- Direct dependencies are pinned. Check them with `pip-audit`.
- Known: `pip-audit` reports CVE-2026-137940 in Pillow 13.0.0, an indirect dependency, with no fixed version
  listed (checked December 2026). This tool decodes photos with OpenCV, not Pillow.

## Model and credits

Face detection and recognition are the work of the [InsightFace](https://github.com/deepinsight/insightface)
project; this tool only calls them. It uses the `buffalo_l` model pack:

| Step | Model |
|---|---|
| Find faces | SCRFD-10GF |
| Recognise them | ResNet50 trained on WebFace600K with ArcFace loss |

The authors publish 99.83% on the LFW benchmark for this pack. Expect worse on everyday photos.

- J. Deng, J. Guo, N. Xue, S. Zafeiriou. *ArcFace: Additive Angular Margin Loss for Deep Face Recognition.* CVPR 2019.
- J. Guo, J. Deng, A. Lattas, S. Zafeiriou. *Sample and Computation Redistribution for Efficient Face Detection.* ICLR 2022.

## Licence

The code is MIT. The InsightFace model it downloads (`buffalo_l`) is released by its authors for
**non-commercial research use only**; check their terms before using this for anything else.

Use it on your own photo library, and follow the privacy laws that apply to face recognition where you live.
