"""
Watcher Droga A - podmiana systemowego dialogu koloru na colorPASTE.

Zasada dzialania (bez C++, bez wstrzykiwania):
  1. Co X ms szuka widocznego klasycznego dialogu ChooseColor (#32770 + edity 706,707,708).
  2. Jak znajdzie: chowa go (SW_HIDE), czyta poczatkowe RGB z editow.
  3. Odpala: WindowsScreenColorCopyPaste.exe --pick --initial "R,G,B" --out <plik_tmp>
  4. Czeka na zakonczenie pickera.
  5. Jak OK (exit 0 + plik "R,G,B"): wpisuje RGB z powrotem do ukrytego dialogu
     (WM_SETTEXT + EN_CHANGE) i klika OK (IDOK=1). Program docelowy dostaje kolor
     tak, jakby uzytkownik wybral go w systemowym dialogu.
  6. Jak Cancel / X / blad (exit != 0): pokazuje dialog z powrotem i oddaje go
     uzytkownikowi. Nie klika OK.

Uruchomienie:
  python watcher.py
  python watcher.py --picker "C:\Tools\WindowsScreenColorCopyPaste.exe"
  python watcher.py --interval 0.12

Wymagania: Windows, Python, pywin32 (win32gui / win32con / win32api).
Uruchom tylko JEDNA instancje watchera na raz.
Watcher musi dzialac na tym samym poziomie uprawnien co programy docelowe
(jesli program docelowy jest jako Administrator, watcher tez musi byc).
"""

import os
import sys
import time
import argparse
import subprocess
import tempfile
import traceback

try:
    import win32gui
    import win32con
    import win32api
    import pywintypes
    _PYWIN32 = True
except ImportError:
    _PYWIN32 = False

DLG_COLOR_RED_EDIT_ID = 706
DLG_COLOR_GREEN_EDIT_ID = 707
DLG_COLOR_BLUE_EDIT_ID = 708
IDOK = 1
IDCANCEL = 2
BM_CLICK = 0x00F5
EN_CHANGE = 0x0300
WM_COMMAND = 0x0111
WM_SETTEXT = 0x000C

LOG_FILE = None
def log(msg: str):
    line = f"[WATCHER] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass  # przy --windows-disable-console nie ma konsoli, stdout moze byc None
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as _f:
                _f.write(line + "\n")
        except Exception:
            pass

def get_base_path():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except NameError:
        return os.getcwd()

def find_visible_color_dialog():
    """Zwraca HWND widocznego klasycznego dialogu koloru albo None."""
    if not _PYWIN32:
        return None
    found = {"hwnd": None}
    def enum_proc(hwnd, _):
        try:
            # Tylko widoczne - ukryty przez nas dialog ma byc ignorowany
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if win32gui.GetClassName(hwnd) != "#32770":
                return True
            h_r = win32gui.GetDlgItem(hwnd, DLG_COLOR_RED_EDIT_ID)
            h_g = win32gui.GetDlgItem(hwnd, DLG_COLOR_GREEN_EDIT_ID)
            h_b = win32gui.GetDlgItem(hwnd, DLG_COLOR_BLUE_EDIT_ID)
            if h_r and h_g and h_b:
                # Sprawdz czy to na pewno edity
                try:
                    if win32gui.GetClassName(h_r).lower() != "edit":
                        return True
                except Exception:
                    return True
                found["hwnd"] = hwnd
                return False
        except Exception:
            return True
        return True
    try:
        win32gui.EnumWindows(enum_proc, None)
    except Exception as e:
        log(f"EnumWindows blad: {e}")
        return None
    return found["hwnd"]

def get_edit_int(hwnd, ctrl_id, default=0):
    try:
        txt = win32gui.GetDlgItemText(hwnd, ctrl_id)
        txt = (txt or "").strip()
        if txt == "":
            return default
        v = int(txt)
        return max(0, min(255, v))
    except Exception:
        return default

def read_initial_rgb(hwnd):
    r = get_edit_int(hwnd, DLG_COLOR_RED_EDIT_ID, 189)
    g = get_edit_int(hwnd, DLG_COLOR_GREEN_EDIT_ID, 100)
    b = get_edit_int(hwnd, DLG_COLOR_BLUE_EDIT_ID, 165)
    return r, g, b

def send_rgb_to_dialog(hwnd, r, g, b):
    """Wpisuje RGB do ukrytego dialogu, tak jak robi to Twoj glowny program."""
    ok_all = True
    for cid, val in [(DLG_COLOR_RED_EDIT_ID, str(r)),
                     (DLG_COLOR_GREEN_EDIT_ID, str(g)),
                     (DLG_COLOR_BLUE_EDIT_ID, str(b))]:
        try:
            h_edit = win32gui.GetDlgItem(hwnd, cid)
            if not h_edit:
                log(f"  Brak kontrolki {cid}")
                ok_all = False
                continue
            win32gui.SendMessage(h_edit, WM_SETTEXT, 0, val)
            time.sleep(0.01)
            # WM_COMMAND: HIWORD=EN_CHANGE (0x0300), LOWORD=ctrl_id, LPARAM=h_edit
            wp = win32api.MAKELONG(cid, EN_CHANGE)
            win32api.PostMessage(hwnd, WM_COMMAND, wp, h_edit)
            time.sleep(0.01)
        except Exception as e:
            log(f"  Blad zapisu {cid}={val}: {e}")
            ok_all = False
    return ok_all

def click_ok(hwnd):
    """Klika OK w ukrytym dialogu. Zwraca True jesli udalo sie wyslac klik."""
    try:
        h_ok = win32gui.GetDlgItem(hwnd, IDOK)
        if h_ok:
            # BM_CLICK na przycisku - dialog dostanie BN_CLICKED i sie zamknie
            win32gui.SendMessage(h_ok, BM_CLICK, 0, 0)
            time.sleep(0.05)
            return True
    except Exception as e:
        log(f"  BM_CLICK blad: {e}")
    try:
        # Fallback: WM_COMMAND IDOK bezposrednio do dialogu
        win32api.PostMessage(hwnd, WM_COMMAND, IDOK, 0)
        time.sleep(0.05)
        return True
    except Exception as e:
        log(f"  WM_COMMAND IDOK blad: {e}")
        return False

def handle_dialog(hwnd, picker_exe, timeout_sec=300):
    title = ""
    try:
        title = win32gui.GetWindowText(hwnd)
    except Exception:
        pass
    log(f"Znaleziono dialog: HWND={hwnd} tytul='{title}'")
    r0, g0, b0 = read_initial_rgb(hwnd)
    log(f"  Poczatkowy kolor z dialogu: {r0},{g0},{b0}")

    # 1. Schowaj dialog - uzytkownik zobaczy tylko migniecie, potem Twoj picker
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
    except Exception as e:
        log(f"  Nie udalo sie schowac dialogu: {e}")
        return False

    # 2. Plik wynikowy - unikalny na to wywolanie, zeby nie odczytac starego
    tmpdir = tempfile.gettempdir()
    out_path = os.path.join(tmpdir, f"colorPASTE_picked_{os.getpid()}_{hwnd}.txt")
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except Exception:
        pass

    # 3. Odpal picker w trybie --pick
    cmd = [picker_exe, "--pick", "--initial", f"{r0},{g0},{b0}", "--out", out_path]
    log(f"  Odpalam picker: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, timeout=timeout_sec)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        log(f"  Picker timeout po {timeout_sec}s, przywracam dialog.")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return False
    except FileNotFoundError:
        log(f"  Nie znaleziono pickera: {picker_exe}. Przywracam dialog.")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        except Exception:
            pass
        return False
    except Exception as e:
        log(f"  Blad odpalenia pickera: {e}\n{traceback.format_exc()}")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        except Exception:
            pass
        return False

    # 4. Cancel / X / blad -> pokaz dialog z powrotem, nie klikaj OK
    if exit_code != 0 or not os.path.exists(out_path):
        log(f"  Picker anulowany (exit={exit_code}), przywracam systemowy dialog.")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            # Oddaj fokus, zeby uzytkownik mogl kliknac Cancel sam
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
        except Exception as e:
            log(f"  Blad przywracania dialogu: {e}")
        return True  # Obsluzony, ale dialog wraca do uzytkownika -> ignoruj go az zniknie

    # 5. OK -> odczytaj wynik
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            content = f.read().strip()
        parts = [p.strip() for p in content.split(",")]
        r, g, b = int(parts[0]), int(parts[1]), int(parts[2])
        r, g, b = max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))
    except Exception as e:
        log(f"  Nie udalo sie odczytac wyniku '{content if 'content' in locals() else ''}': {e}. Przywracam dialog.")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        except Exception:
            pass
        return True

    log(f"  Picker OK: {r},{g},{b}. Wpisuje do ukrytego dialogu i klika OK...")
    try:
        send_rgb_to_dialog(hwnd, r, g, b)
        time.sleep(0.05)
        click_ok(hwnd)
        # Poczekaj chwile, czy dialog sie zamknal (czyli program odebral OK)
        for _ in range(20):
            time.sleep(0.05)
            try:
                if not win32gui.IsWindow(hwnd):
                    break
            except Exception:
                break
        try:
            still = win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)
        except Exception:
            still = False
        if still:
            log("  Dialog nadal widoczny po kliknieciu OK, pokazuje go (uzytkownik dokliknie OK).")
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            except Exception:
                pass
        else:
            log("  Dialog zamkniety przez OK. Gotowe.")
    except Exception as e:
        log(f"  Blad przy wpisywaniu / OK: {e}\n{traceback.format_exc()}")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        except Exception:
            pass
    finally:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except Exception:
            pass
    return True

def main():
    ap = argparse.ArgumentParser(description="Watcher Droga A - podmiana systemowego dialogu koloru")
    ap.add_argument("--picker", default="", help="Sciezka do WindowsScreenColorCopyPaste.exe (domyslnie ten sam folder co watcher)")
    ap.add_argument("--interval", type=float, default=0.15, help="Co ile sekund szukac dialogu (domyslnie 0.15)")
    ap.add_argument("--timeout", type=int, default=300, help="Timeout pickera w sekundach")
    ap.add_argument("--test-find", action="store_true", help="Tylko znajdz dialog i wypisz HWND, bez chowania")
    ap.add_argument("--log-file", default="", help="Dodatkowo zapisuj logi do pliku, np. C:\\Temp\\watcher.log (przydaje sie jak nie ma konsoli)")
    args = ap.parse_args()

    global LOG_FILE
    if args.log_file:
        LOG_FILE = args.log_file
        try:
            os.makedirs(os.path.dirname(os.path.abspath(LOG_FILE)), exist_ok=True)
        except Exception:
            pass
    if not _PYWIN32:
        log("Brak pywin32. Zainstaluj: pip install pywin32")
        sys.exit(1)

    base = get_base_path()
    picker_exe = args.picker
    if not picker_exe:
        # Szukaj w kolejnosci: ten sam folder, CWD
        for cand in [os.path.join(base, "WindowsScreenColorCopyPaste.exe"),
                     os.path.join(os.getcwd(), "WindowsScreenColorCopyPaste.exe")]:
            if os.path.exists(cand):
                picker_exe = cand
                break
        if not picker_exe:
            picker_exe = os.path.join(base, "WindowsScreenColorCopyPaste.exe")
    log(f"Watcher start. Picker: {picker_exe}")
    log(f"Interwal: {args.interval}s. Ctrl+C = stop.")
    if not os.path.exists(picker_exe):
        log(f"UWAGA: picker nie istnieje pod ta sciezka. Popraw --picker albo zbuduj exe (PyInstaller --onedir).")

    # HWND dialogow, ktore po Cancel wrocily do uzytkownika - ignoruj az znikna
    ignored = set()

    try:
        while True:
            # Czysc ignored: dialogi, ktore juz zniknely
            if ignored:
                still = set()
                for h in list(ignored):
                    try:
                        if win32gui.IsWindow(h):
                            still.add(h)
                    except Exception:
                        pass
                ignored = still

            hwnd = find_visible_color_dialog()
            if hwnd and hwnd not in ignored:
                if args.test_find:
                    try:
                        t = win32gui.GetWindowText(hwnd)
                    except Exception:
                        t = ""
                    log(f"TEST: znaleziono dialog HWND={hwnd} tytul='{t}'")
                    time.sleep(1.0)
                    continue
                # handle_dialog blokuje petle na czas pickera - to zamierzone,
                # bo dialog jest modalny i i tak nic innego sie nie dzieje
                was_cancel = handle_dialog(hwnd, picker_exe, timeout_sec=args.timeout)
                # Jesli picker anulowal, dialog wrocil do uzytkownika - ignoruj go
                # az uzytkownik sam go zamknie, inaczej watcher od razu by go znowu schowal
                try:
                    if win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd):
                        ignored.add(hwnd)
                        log(f"Dialog {hwnd} wrocil po Cancel, ignoruje go az zniknie.")
                except Exception:
                    pass
            time.sleep(max(0.05, args.interval))
    except KeyboardInterrupt:
        log("Stop (Ctrl+C).")
        sys.exit(0)

if __name__ == "__main__":
    main()
