"""Main-thread desktop windows, tray messages, and the active-time timer."""

from __future__ import annotations

import logging
from pathlib import Path
import sys
from threading import Thread
import tkinter as tk
from dataclasses import replace
from queue import Empty, SimpleQueue
from time import monotonic, sleep, time

from .app import App, ROAM_OFF, data_dir, game_data_dir
from .desktop import desktop_unlocked
from .game import ExpeditionReturnNotice
from .startup import STARTUP_ARGUMENT, STARTUP_HANDOFF_ARGUMENT, managed_executable
from .tray import Tray
from .ui import FloatingPet, MainWindow
from .update_install import (FAILED_ARGUMENT, INSTALL_ARGUMENT, RESTART_ARGUMENT,
                             finish_restart, install_update, is_stage, launch_executable,
                             launch_installer)
from .updates import discard_stage
from .visitors import DesktopVisits


OPEN_REQUEST = "open.request"


def _claim_single_instance(*, wait: float = 0):
    """Return a lock handle if we are the only instance, else None.

    Two copies both own the save file and will overwrite each other's progress,
    so a second launch bows out. The lock is a file in the data directory rather
    than a named mutex: the data directory is the thing actually being guarded,
    and a file lock still works when the two processes sit on opposite sides of
    a sandbox boundary (where a Global\\ mutex may be unreachable). Windows
    drops the lock automatically when the process exits, so a crash cannot leave
    the app permanently unlaunchable.
    """
    import msvcrt

    path = game_data_dir() / "instance.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+b")
    except OSError:
        return None
    deadline = monotonic() + wait
    while True:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return handle
        except OSError:
            if monotonic() >= deadline:
                handle.close()
                return None
            sleep(.1)


def _request_open_window() -> None:
    try:
        folder = data_dir()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / OPEN_REQUEST).touch()
    except OSError:
        logging.exception("Could not notify the running application")


def _take_open_request(folder: Path) -> bool:
    path = folder / OPEN_REQUEST
    try:
        requested_at = path.stat().st_mtime
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logging.exception("Could not read the open-window request")
        return False
    return time() - requested_at <= 30


def _start_managed_copy(app: App, *, hidden: bool) -> bool:
    target = app.startup_executable
    if target is None or target.resolve() == Path(sys.executable).resolve():
        return False
    args = (STARTUP_HANDOFF_ARGUMENT, STARTUP_ARGUMENT) if hidden else (STARTUP_HANDOFF_ARGUMENT,)
    try:
        launch_executable(target, *args)
    except OSError:
        app.startup_error = True
        logging.exception("Could not launch the installed copy")
        return False
    return True


def _run_session(root, app: App, *, from_startup: bool, restarted_from: Path | None, update_failed: bool) -> None:
    if restarted_from is not None:
        app.update_status = "install_failed" if update_failed else "current"
    window = MainWindow(root, app)
    visits = DesktopVisits(root, app, window.refresh_incense)
    state = {"pet": None, "quitting": False, "restarting": False}
    mailbox = SimpleQueue()
    jobs = {"poll": None, "office": None}
    finishing_update = restarted_from is not None

    def sync_pet() -> None:
        if app.config.floating_pet and state["pet"] is None:
            state["pet"] = FloatingPet(
                root, app, on_click=lambda: window.show(home=True),
                on_open_settings=lambda: apply([]), on_quit=quit_app,
                on_context_menu=tray.show_menu,
                menu_is_open=lambda: tray.menu_open,
            )
        elif not app.config.floating_pet and state["pet"] is not None:
            state["pet"].destroy()
            state["pet"] = None

    def apply(events: list[str]) -> None:
        if state["quitting"]:
            return
        if tray.menu_open:
            mailbox.put(("update", events))
            return

        # Each surface is refreshed independently. One of them raising must not
        # take the others down with it — a broken floating pet used to stop the
        # tray tooltip updating too, which made the cause hard to spot.
        def surface(name, fn):
            try:
                fn()
            except Exception:
                logging.exception("%s failed to render", name)

        surface("window", lambda: window.render(events))
        surface("visitors", visits.sync)
        surface("pet", sync_pet)
        pet = state["pet"]
        if pet is not None:
            surface("pet", pet.render)
            returns = [event for event in events if isinstance(event, ExpeditionReturnNotice)]
            if returns:
                surface("pet alert", lambda: pet.say("\n".join(returns), expedition_return=True))
            else:
                note = events[-1] if events else None
                if note:
                    surface("pet alert", lambda: pet.say(note))
        surface("tray", tray.refresh)

    def toggle_pet() -> None:
        cfg = replace(app.config)
        cfg.floating_pet = not cfg.floating_pet
        cfg.save(app.config_path)
        app.config = cfg
        window.vars["floating_pet"].set(cfg.floating_pet)
        apply([])
        tray.refresh_menu()

    def toggle_work_timer() -> None:
        cfg = replace(app.config, work_timer_enabled=not app.config.work_timer_enabled)
        cfg.save(app.config_path)
        app.config = cfg
        window.vars["work_timer_enabled"].set(cfg.work_timer_enabled)
        pet = state["pet"]
        if pet is not None:
            pet.refresh_work_countdown()
        tray.refresh_menu()

    def set_roam_mode(mode: str) -> None:
        cfg = replace(app.config)
        cfg.pet_roam_mode = mode
        if mode != ROAM_OFF:
            cfg.floating_pet = True
        cfg.save(app.config_path)
        app.config = cfg
        window.vars["floating_pet"].set(cfg.floating_pet)
        apply([])
        tray.refresh_menu()

    def quit_app() -> None:
        state["quitting"] = True
        root.quit()

    def switch_to_managed() -> None:
        if _start_managed_copy(app, hidden=not window.winfo_viewable()):
            state["restarting"] = True
            quit_app()

    def settings_changed(_event) -> None:
        apply([])
        if not finishing_update:
            switch_to_managed()

    def update_restart_finished() -> None:
        nonlocal finishing_update
        finishing_update = False
        if not update_failed:
            switch_to_managed()

    def office_tick() -> None:
        if state["quitting"]:
            return
        try:
            pet = state["pet"]
            if pet is not None:
                pet.refresh_work_countdown()
        except Exception:
            logging.exception("Work countdown could not be displayed")
        try:
            app.tick_office(monotonic(), desktop_unlocked())
            if app.ready and not tray.menu_open:
                window.refresh_office_clock()
        except Exception as exc:
            logging.exception("Office timer failed")
            app.error = str(exc)
            apply([])
        if _take_open_request(app.dir):
            mailbox.put(("open", None))
        app.check_updates_if_due(time())
        jobs["office"] = root.after(1000, office_tick)

    actions = {"open": window.show, "toggle_pet": toggle_pet, "quit": quit_app,
               "toggle_incense": window.toggle_incense, "toggle_work_timer": toggle_work_timer,
               "update_restart_finished": update_restart_finished}

    def poll() -> None:
        # The native popup must close before actions can replace its menu or
        # stop its owner thread. Pet and tray both use this one popup.
        if tray.menu_open:
            jobs["poll"] = root.after(75, poll)
            return
        for _ in range(100):
            try:
                action, value = mailbox.get_nowait()
            except Empty:
                break
            try:
                if action == "update":
                    apply(value)
                elif action == "roam":
                    set_roam_mode(value)
                else:
                    actions[action]()
            except Exception:
                logging.exception("UI action %s failed", action)
            if state["quitting"]:
                return
        update = app.take_staged_update()
        if update is not None:
            try:
                if app.game.initialized:
                    app.game.save()
                launch_installer(update, start_hidden=not window.winfo_viewable())
            except OSError:
                logging.exception("Could not start the update installer")
                try:
                    discard_stage(update.directory)
                except OSError:
                    logging.exception("Could not remove the unused update")
                app.update_status = "install_failed"
                apply([])
            else:
                state["restarting"] = True
                quit_app()
                return
        jobs["poll"] = root.after(75, poll)

    # These callbacks retain only a plain queue, never a Tk object or bound widget method.
    tray = Tray(app, on_open=lambda: mailbox.put(("open", None)),
                on_toggle_pet=lambda: mailbox.put(("toggle_pet", None)),
                on_roam_mode=lambda mode: mailbox.put(("roam", mode)),
                on_quit=lambda: mailbox.put(("quit", None)),
                on_toggle_incense=lambda: mailbox.put(("toggle_incense", None)),
                on_toggle_work_timer=lambda: mailbox.put(("toggle_work_timer", None)))

    app.subscribe(lambda events: mailbox.put(("update", events)))
    window.bind("<<SettingsChanged>>", settings_changed)
    window.bind("<<PinChanged>>", lambda _e: apply([]))
    window.bind("<<IncenseChanged>>", lambda _e: visits.sync())

    tray.start()
    app.start(check_updates=restarted_from is None)
    jobs["office"] = root.after(0, office_tick)
    jobs["poll"] = root.after(0, poll)
    if not from_startup:
        window.show()
    if restarted_from is not None:
        def complete_restart() -> None:
            finish_restart(restarted_from)
            mailbox.put(("update_restart_finished", None))

        root.after_idle(lambda: Thread(target=complete_restart,
                                       name="pokeofficebar-update-cleanup", daemon=True).start())

    try:
        root.mainloop()
    except KeyboardInterrupt:
        quit_app()
    finally:
        state["quitting"] = True
        app.listeners.clear()
        visits.close()
        try:
            app.stop(restarting=state["restarting"])
        except Exception:
            logging.exception("Session could not be saved during shutdown")
        tray.stop()
        for job in jobs.values():
            if job is not None:
                root.after_cancel(job)
        for widget in root.winfo_children():
            widget.destroy()


def main() -> int:
    args = sys.argv[1:]
    from_startup = STARTUP_ARGUMENT in args
    if args[:1] == [INSTALL_ARGUMENT]:
        if len(args) < 3:
            return 1
        return install_update(Path(args[1]).resolve(), args[2], start_hidden=from_startup)
    restarted_from = None
    if args[:1] == [RESTART_ARGUMENT]:
        if len(args) < 2 or not getattr(sys, "frozen", False):
            return 1
        stage = Path(args[1]).resolve()
        if not is_stage(stage, Path(sys.executable).resolve()):
            return 1
        restarted_from = stage
    handoff = STARTUP_HANDOFF_ARGUMENT in args
    lock = _claim_single_instance(wait=10 if handoff else 0)
    if lock is None:
        if not from_startup and restarted_from is None:
            _request_open_window()
        return 0
    root = None
    try:
        app = App()
        if from_startup and restarted_from is None and not app.config.start_with_windows:
            return 0
        running_installed = (getattr(sys, "frozen", False)
                             and Path(sys.executable).resolve() == managed_executable().resolve())
        app.sync_windows_startup(register=not (from_startup and running_installed))
        if restarted_from is None and _start_managed_copy(app, hidden=from_startup):
            return 0

        root = tk.Tk()
        root.withdraw()

        def callback_error(error_type, error, traceback):
            logging.error("Tk callback failed", exc_info=(error_type, error, traceback))

        root.report_callback_exception = callback_error
        _run_session(root, app, from_startup=from_startup, restarted_from=restarted_from,
                     update_failed=FAILED_ARGUMENT in args)
        return 0
    finally:
        try:
            if root is not None:
                root.destroy()
        finally:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
