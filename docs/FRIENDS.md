# Running it for a friend

Your friend uses only their OneDrive and one sign-in code. They install nothing and never connect to your
computer, so no VPN or Tailscale is needed.

## Before you start: tell them

- You will have permission to **read and change all files** in their OneDrive until you sign out.
- Their photos are read into your computer's memory, and you keep a list of matching file names and links.
- Face matching makes mistakes, so they must check the list before anything moves.
- The face model is for non-commercial research use only. Do not charge for this.

Only do this for someone who asks, about their own photo library.

## Message to send your friend

> 1. In OneDrive, create a folder called **FaceMover**, and inside it a folder called **faces**.
> 2. Upload 3 to 8 clear photos of the person into **faces**, ideally with nobody else in them.
>    Keep the FaceMover folder outside the folders you want cleaned.
> 3. Tell me which folder to clean, for example **Pictures**.
> 4. When we are both free, I will send you a code. Open <https://www.microsoft.com/link>, enter it and
>    sign in with your **personal** Microsoft account. It asks to read and edit your files.
>    The code lasts about 15 minutes. Only enter a code you are expecting from me.
> 5. Later, a file called **matches.csv** appears in **FaceMover**. Open it and check the links.
>    In the `move` column, `yes` will be moved and `no` will stay. Change any that are wrong.
>    Save it with the same name, as **CSV** (comma separated), not as an Excel workbook. Then tell me.
> 6. Your photos move to **Archive**, keeping their folder names. Nothing is deleted.
> 7. Afterwards, remove the app at <https://account.live.com/consent/Manage>.

## What you run

Set up the tool once as in the [README](../README.md). Use a short name for each friend; `sam` here.

```bash
export ONEDRIVE_CLIENT_ID=your-client-id
```

1. Sign them in, while they are available to enter the code:

```bash
python face_mover.py sign-in --profile sam
```

2. Scan. The list is put in their FaceMover folder when the scan finishes:

```bash
python face_mover.py scan --profile sam --faces-from FaceMover/faces --folder Pictures --share FaceMover
```

3. After they say they have reviewed it, move. Only photos marked `yes` in their copy are moved:

```bash
python face_mover.py move --profile sam --share FaceMover --to Archive --not-inside Pictures
```

4. If they want it reversed:

```bash
python face_mover.py undo --profile sam
```

5. When finished, forget their sign-in and delete your copy of their lists:

```bash
python face_mover.py sign-out --profile sam
```

```bash
rm -r profiles/sam
```

Do not run `sign-out` or delete the folder before you are sure they will not want `undo`.

## Good to know

- Each profile has its own sign-in, in your system keychain, and its own lists in `profiles/<name>/`.
- A large library takes hours. Keep your computer awake, and run one friend at a time.
- If a scan stops, run the same command again to carry on.
- Editing the shared list can only change `yes` or `no` for photos the scan listed.
