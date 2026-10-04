import os
import sys
import time
import shutil
import logging
import threading

import win32api
import win32file
import pystray
from PIL import Image, ImageDraw

# ----------------------------------------------------------------------------
# CONFIG - adjust these to taste
# ----------------------------------------------------------------------------
DEST_ROOT = r"C:\usbCopy"          # Where everything gets copied to
POLL_INTERVAL_SECONDS = 2          # How often to check for newly plugged drives
MOUNT_SETTLE_SECONDS = 1.5         # Small delay after detecting a drive, so
                                    # Windows finishes mounting it before we read it

# "overwrite" -> every time a drive is (re)plugged, copy everything again,
#                replacing files that already exist. Simplest & most
#                predictable: the destination always matches what's on the
#                drive right now.
# "skip"      -> never touch a file that already exists at the destination;
#                only new files/folders get copied in.
COPY_MODE = "overwrite"

# If True, any removable drive that's already plugged in at the moment the
# script starts gets copied right away too (not just ones plugged in
# afterwards). Set to False if you only want *newly* plugged-in drives to
# trigger a copy.
COPY_ALREADY_CONNECTED_ON_START = True

LOG_FILENAME = "usb_auto_copy.log"

# ----------------------------------------------------------------------------
# LOGGING (file always, console only if one exists - e.g. not under pythonw)
# ----------------------------------------------------------------------------
os.makedirs(DEST_ROOT, exist_ok=True)
LOG_PATH = os.path.join(DEST_ROOT, LOG_FILENAME)

logger = logging.getLogger("usb_auto_copy")
logger.setLevel(logging.INFO)

_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
file_handler.setFormatter(_fmt)
logger.addHandler(file_handler)

if sys.stdout is not None:  # sys.stdout is None when run via pythonw.exe
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(_fmt)
    logger.addHandler(console_handler)


# ----------------------------------------------------------------------------
# DRIVE DETECTION
# ----------------------------------------------------------------------------
def list_removable_drives():
    """Return drive letters (e.g. ['E:\\\\']) currently mounted as removable disks."""
    drives = []
    try:
        raw = win32api.GetLogicalDriveStrings()
        for drive in raw.split("\000"):
            if not drive:
                continue
            try:
                if win32file.GetDriveType(drive) == win32file.DRIVE_REMOVABLE:
                    drives.append(drive)
            except Exception:
                continue
    except Exception as e:
        logger.error(f"Failed to enumerate drives: {e}")
    return drives


def get_drive_identity(drive_letter):
    """
    Build a filesystem-safe folder name that identifies this physical USB
    drive (volume label + serial number), so the same stick always maps
    to the same destination subfolder.
    """
    volume_name, serial_number = "", 0
    try:
        volume_name, serial_number, _, _, _ = win32api.GetVolumeInformation(drive_letter)
    except Exception:
        pass  # keep defaults; drive may still be settling

    label = (volume_name or "USB").strip()
    safe_label = "".join(c for c in label if c.isalnum() or c in (" ", "-", "_")).strip()
    safe_label = safe_label or "USB"
    serial_hex = f"{serial_number:08X}" if serial_number else "00000000"
    return f"{safe_label}_{serial_hex}"


# ----------------------------------------------------------------------------
# COPY LOGIC
# ----------------------------------------------------------------------------
def copy_drive(drive_letter):
    try:
        time.sleep(MOUNT_SETTLE_SECONDS)  # let Windows finish mounting

        identity = get_drive_identity(drive_letter)
        dest_dir = os.path.join(DEST_ROOT, identity)
        logger.info(f"Drive detected: {drive_letter} -> copying to '{dest_dir}' (mode={COPY_MODE})")

        try:
            os.makedirs(dest_dir, exist_ok=True)
        except Exception as e:
            logger.error(f"Could not create destination folder {dest_dir}: {e}")
            return

        copied, skipped, failed = 0, 0, 0

        for root, dirs, files in os.walk(drive_letter):
            rel_path = os.path.relpath(root, drive_letter)
            target_root = dest_dir if rel_path == "." else os.path.join(dest_dir, rel_path)

            try:
                os.makedirs(target_root, exist_ok=True)
            except Exception as e:
                logger.warning(f"Could not create folder {target_root}: {e}")
                continue

            for filename in files:
                src_file = os.path.join(root, filename)
                dst_file = os.path.join(target_root, filename)

                if COPY_MODE == "skip" and os.path.exists(dst_file):
                    skipped += 1
                    continue

                try:
                    shutil.copy2(src_file, dst_file)
                    copied += 1
                except Exception as e:
                    failed += 1
                    logger.warning(f"Failed to copy '{src_file}': {e}")

        logger.info(
            f"Finished {drive_letter} -> '{dest_dir}' "
            f"(copied: {copied}, skipped: {skipped}, failed: {failed})"
        )

    except Exception as e:
        # Catch-all so a mid-copy drive removal or unexpected error never
        # kills the background thread or the app.
        logger.error(f"Unexpected error while copying {drive_letter}: {e}")


# ----------------------------------------------------------------------------
# WATCHER LOOP (runs in its own background thread)
# ----------------------------------------------------------------------------
def watch_drives(stop_event):
    known_drives = set(list_removable_drives())
    logger.info(f"Watcher started. Currently connected removable drives: {known_drives or 'none'}")

    if known_drives and COPY_ALREADY_CONNECTED_ON_START:
        logger.info(f"Copying already-connected drive(s) found at startup: {known_drives}")
        for drive in known_drives:
            threading.Thread(target=copy_drive, args=(drive,), daemon=True).start()

    while not stop_event.is_set():
        try:
            current_drives = set(list_removable_drives())
            new_drives = current_drives - known_drives

            for drive in new_drives:
                threading.Thread(target=copy_drive, args=(drive,), daemon=True).start()

            known_drives = current_drives
        except Exception as e:
            logger.error(f"Watcher loop error: {e}")

        stop_event.wait(POLL_INTERVAL_SECONDS)


# ----------------------------------------------------------------------------
# TRAY ICON
# ----------------------------------------------------------------------------
stop_event = threading.Event()


def create_tray_image():
    img = Image.new("RGB", (64, 64), color=(32, 32, 32))
    draw = ImageDraw.Draw(img)
    draw.rectangle((14, 22, 50, 48), fill=(0, 153, 221))   # USB body
    draw.rectangle((24, 10, 40, 22), fill=(0, 153, 221))   # USB connector
    return img


def open_folder(icon=None, item=None):
    try:
        os.startfile(DEST_ROOT)
    except Exception as e:
        logger.error(f"Could not open destination folder: {e}")


def open_log(icon=None, item=None):
    try:
        os.startfile(LOG_PATH)
    except Exception as e:
        logger.error(f"Could not open log file: {e}")


def quit_app(icon, item):
    logger.info("USB Auto Copy stopping (user requested exit).")
    stop_event.set()
    icon.stop()


def setup(icon):
    icon.visible = True
    logger.info(f"USB Auto Copy started. Destination folder: {DEST_ROOT}")
    threading.Thread(target=watch_drives, args=(stop_event,), daemon=True).start()


def main():
    if os.name != "nt":
        print("This tool only works on Windows.")
        sys.exit(1)

    menu = pystray.Menu(
        pystray.MenuItem("Open destination folder", open_folder),
        pystray.MenuItem("Open log file", open_log),
        pystray.MenuItem("Exit", quit_app),
    )
    icon = pystray.Icon("usb_auto_copy", create_tray_image(), "USB Auto Copy", menu)
    icon.run(setup=setup)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logger.error(f"Fatal error, exiting: {e}")
        sys.exit(1)
