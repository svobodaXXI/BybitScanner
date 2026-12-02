"""Read-only, two-stage psychological warning for the 20-RO rule."""
from __future__ import annotations

import io
import threading
import tkinter as tk
import zipfile
from pathlib import Path

LIMIT = 20  # The owner's fixed psychological threshold, not a new sizing rule.
ASSETS = Path(__file__).with_name("treasure_guardian_deadlands_assets.zip")
GREED_ARTWORK = Path(__file__).with_name("greed_warning.jpg")


class ThresholdLatch:
    """One warning per observed excursion above 20; unknown is not a reset."""

    def __init__(self) -> None:
        self.warned = False

    def observe(self, used: int | None) -> bool:
        if used is None:
            return False
        if used <= LIMIT:
            self.warned = False
            return False
        if self.warned:
            return False
        self.warned = True
        return True


def _play_warning_sound(data: bytes) -> None:
    try:
        import winsound
        winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except (ImportError, RuntimeError):
        pass  # Sound failure must not block the warning or the counter.


class DeadlandsWarning:
    """Owned by the Tk thread; no exchange calls, global input grab or worker waits."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.latch = ThresholdLatch()
        self.window: tk.Toplevel | None = None

    def observe(self, used: int | None) -> None:
        if self.latch.observe(used):
            self.show()

    def _remove_window(self) -> None:
        window, self.window = self.window, None
        if window is not None and window.winfo_exists():
            window.destroy()

    def _new_window(self, width: int, height: int) -> tk.Toplevel:
        self._remove_window()
        window = tk.Toplevel(self.root)
        self.window = window
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.configure(bg="#080808")
        x = (window.winfo_screenwidth() - width) // 2
        y = (window.winfo_screenheight() - height) // 2
        window.geometry(f"{width}x{height}+{x}+{y}")
        return window

    def _present(self, window: tk.Toplevel) -> None:
        window.deiconify()
        window.lift()
        window.focus_force()

    def _artwork_window(self, title: str, image_data: bytes | None, fallback: str,
                        dismiss_primary: bool) -> tk.Toplevel:
        width = int(self.root.winfo_screenwidth() * 0.9)
        height = int(self.root.winfo_screenheight() * 0.9)
        window = self._new_window(width, height)
        window.title(title)

        def dismiss() -> None:
            if dismiss_primary:
                self._dismiss_primary(window)
            elif self.window is window:
                self._remove_window()

        window.protocol("WM_DELETE_WINDOW", dismiss)
        window.bind("<Escape>", lambda _event: dismiss())

        # Both illustrations use the same window and aspect-preserving renderer.
        frame = tk.Frame(window, bg="#080808")
        frame.place(relx=0.5, rely=0.5, anchor="center", width=width, height=height)
        artwork = None
        if image_data:
            try:
                from PIL import Image, ImageTk
                with Image.open(io.BytesIO(image_data)) as image:
                    scale = min(width / image.width, height / image.height)
                    image = image.resize((max(1, int(image.width * scale)),
                                          max(1, int(image.height * scale))),
                                         Image.Resampling.LANCZOS)
                    artwork = ImageTk.PhotoImage(image, master=window)
                frame.place_configure(width=artwork.width(), height=artwork.height())
            except (ImportError, OSError, tk.TclError):
                pass

        if artwork is not None:
            label = tk.Label(frame, image=artwork, bg="#080808", borderwidth=0)
            label.image = artwork
            label.place(relwidth=1, relheight=1)
        else:
            tk.Label(frame, bg="#080808", fg="#e8e8e8", font=("Georgia", 28),
                     justify="center", wraplength=int(width * 0.75),
                     text=fallback).place(relx=0.5, rely=0.5, anchor="center")

        tk.Button(frame, text="×", command=dismiss,
                  bg="#101010", fg="#eeeeee", activebackground="#333333",
                  activeforeground="#ffffff", font=("Segoe UI", 26, "bold"),
                  cursor="hand2", relief="raised").place(
                      relx=0.94, rely=0.015, relwidth=0.052, relheight=0.075)
        self._present(window)
        return window

    def show(self) -> None:
        image_data = sound = None
        try:
            with zipfile.ZipFile(ASSETS) as archive:
                image_data = archive.read("deadlands_warning.jpg")
                sound = archive.read("deadlands_bell_raven.wav")
        except (OSError, KeyError, zipfile.BadZipFile):
            pass
        self._artwork_window(
            "Тропа мёртвых", image_data,
            "Милорд, вы ступили на тропу мёртвых.\n\n"
            "Здесь покоятся те, кто предпочёл жадность благоразумию.\n\n"
            "Вы превысили лимит в 20 рабочих объёмов.\n"
            "Не перегружайте первое плечо.\n"
            "Сохраните войска для следующих сражений.", True)
        if sound:
            threading.Thread(target=_play_warning_sound, args=(sound,), daemon=True,
                             name="swordcounter-warning-sound").start()

    def _dismiss_primary(self, window: tk.Toplevel) -> None:
        if self.window is not window:
            return  # A duplicate close event cannot create a second window.
        self._remove_window()
        self._show_secondary()

    def _show_secondary(self) -> None:
        try:
            image_data = GREED_ARTWORK.read_bytes()
        except OSError:
            image_data = None
        self._artwork_window("Жадность порождает бедность", image_data,
                             "Жадность порождает бедность", False)
