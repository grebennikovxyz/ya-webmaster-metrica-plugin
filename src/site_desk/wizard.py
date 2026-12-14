"""Native setup window adapted from Ya-Ma, copyright 2026 Антон Гребенников (Apache-2.0)."""

import os
import threading
import webbrowser
from queue import Empty, Queue

import httpx

from . import search_api
from . import setup_auth as auth


def window(account="", service=None, manage=False):
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("Ya-Webmaster — подключение к Яндексу")
    box = ttk.Frame(root, padding=24)
    box.pack(fill="both", expand=True)
    login = tk.StringVar(value=account)
    client = tk.StringVar(value=os.environ.get("YA_WEBMASTER_CLIENT_ID", ""))
    code, feedback = tk.StringVar(), tk.StringVar()
    management = tk.BooleanVar(value=manage)
    checked = {
        s: tk.BooleanVar(value=service in (None, "both", s)) for s in auth.SCOPES
    }
    session = None
    expected = {}

    def label(text, **opts):
        ttk.Label(box, text=text, wraplength=510, justify="left", **opts).pack(
            anchor="w", pady=3
        )

    def page(step, title):
        feedback.set("")
        for widget in box.winfo_children():
            widget.destroy()
        if step:
            label(f"Шаг {step} из 3")
        label(title, font=("TkDefaultFont", 16, "bold"))

    def field(title, variable, mask=""):
        label(title)
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(0, 8))
        entry = ttk.Entry(
            row, textvariable=variable, show=mask, width=48, exportselection=False
        )
        entry.pack(side="left", fill="x", expand=True)

        def paste(event=None):
            entry.focus_set()
            try:
                value = entry.clipboard_get()
            except tk.TclError:
                value = ""
            if not value:
                feedback.set("Не удалось вставить текст. Скопируйте его ещё раз.")
                return "break"
            if entry.selection_present():
                entry.icursor("sel.first")
                entry.delete("sel.first", "sel.last")
            entry.insert("insert", value)
            feedback.set("")
            return "break"

        ttk.Button(row, text="Вставить", command=paste).pack(side="right", padx=(6, 0))
        menu = tk.Menu(entry, tearoff=False)
        menu.add_command(label="Вставить", command=paste)
        entry.bind(
            "<Button-3>", lambda event: menu.tk_popup(event.x_root, event.y_root)
        )
        entry.bind("<<Paste>>", paste)
        if root.tk.call("tk", "windowingsystem") == "win32":
            # Windows sends VK_V (0x56) even when the active layout types "м".
            entry.bind(
                "<Control-KeyPress>",
                lambda event: paste() if event.keycode == 0x56 else None,
            )
        return entry

    def nav(title, action, back=None):
        ttk.Label(
            box, textvariable=feedback, foreground="#923525", wraplength=510
        ).pack(anchor="w")
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(12, 0))
        if back:
            ttk.Button(row, text="Назад", command=back).pack(side="left")
        ttk.Button(row, text=title, command=action).pack(side="right")

    def open_page(url):
        try:
            opened = webbrowser.open(url)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            feedback.set(
                "Браузер не открылся. Проверьте браузер по умолчанию и нажмите кнопку ещё раз."
            )

    def selected():
        return tuple(s for s, var in checked.items() if var.get())

    def cloud_setup(folder_id=""):
        page(None, "Поиск Яндекса и Вордстат")
        back = root.destroy if service in ("wordstat", "search-api") else choose
        try:
            revision = search_api.connection_revision()
        except Exception:  # noqa: BLE001 - never expose local state paths
            label(
                "Не удалось прочитать состояние подключения. Проверьте доступ к хранилищу."
            )
            nav("Повторить", cloud_setup, back)
            return
        label(search_api.BILLING, foreground="#923525")
        label(search_api.PRICING)
        ttk.Button(
            box,
            text="Открыть тарифы Яндекса",
            command=lambda: open_page(search_api.PRICING),
        ).pack(anchor="w", pady=4)
        label(
            "Укажите каталог Яндекс Cloud и API-ключ сервисного аккаунта. Назначьте аккаунту в этом каталоге роль search-api.webSearch.user и создайте ключ с областью yc.search-api.execute."
        )
        ttk.Button(
            box,
            text="Открыть консоль Яндекс Cloud",
            command=lambda: open_page("https://console.yandex.cloud/"),
        ).pack(anchor="w", pady=4)
        ttk.Button(
            box,
            text="Инструкция Яндекса по подключению",
            command=lambda: open_page(search_api.DOCS),
        ).pack(anchor="w", pady=4)
        folder = tk.StringVar(value=folder_id)
        key = tk.StringVar()
        field("Folder ID — идентификатор каталога", folder).focus_set()
        field("API-ключ сервисного аккаунта", key, "*")
        label(
            "Мастер проверит доступ через бесплатный справочник регионов и сохранит ключ на этом компьютере. Платный отчёт можно запросить после подключения."
        )

        def save_verified(credentials):
            try:
                search_api.save_connection(*credentials, expected=revision)
            except search_api.SearchAPIConflict as exc:
                cloud_setup()
                feedback.set(str(exc))
                return
            except Exception:  # noqa: BLE001 - storage errors can contain private details
                cloud_setup(credentials[0])
                feedback.set(
                    "Не удалось сохранить ключ. Проверьте системное хранилище учётных данных."
                )
                return
            page(None, "Поиск и Вордстат настроены")
            label(f"Общий каталог Поиска и Вордстата — {credentials[0]}.")
            label("Справочник регионов получен. Ключ сохранён в системном хранилище.")
            ttk.Button(box, text="Готово", command=root.destroy).pack(
                anchor="e", pady=10
            )

        def enable():
            args = folder.get(), key.get()
            key.set("")
            run_check(
                "Проверяем доступ к справочнику регионов…",
                lambda: search_api.check_connection(*args),
                save_verified,
                lambda: cloud_setup(args[0]),
            )

        nav("Включить платные Поиск и Вордстат", enable, back)

    def choose():
        page(1, "Какой аккаунт подключить?")
        field("Логин или почта Яндекса", login).focus_set()
        label("Что проверить")
        for s, title in auth.NAMES.items():
            ttk.Checkbutton(box, text=title, variable=checked[s]).pack(
                anchor="w", pady=2
            )
        label("Права доступа")
        ttk.Radiobutton(
            box, text="Только чтение", variable=management, value=False
        ).pack(anchor="w")
        ttk.Radiobutton(
            box, text="Чтение и управление", variable=management, value=True
        ).pack(anchor="w")
        label(
            "Управление позволяет добавлять сайты, создавать и изменять счётчики и цели. При входе мастер проверит аккаунт и прочитает списки сайтов и счётчиков."
        )

        def next_step():
            try:
                auth.account_name(login.get())
                if not selected():
                    raise auth.SetupError("Выберите хотя бы один сервис.")
            except auth.SetupError as exc:
                feedback.set(str(exc))
            else:
                application()

        if service is None:
            ttk.Button(
                box, text="Подключить Поиск и Вордстат (платно)", command=cloud_setup
            ).pack(anchor="w", pady=5)
        nav("Далее", next_step)

    def run_check(title, work, done, retry):
        page(None, title)
        progress = ttk.Progressbar(box, mode="indeterminate")
        progress.pack(fill="x", pady=10)
        progress.start()
        results = Queue()

        def worker():
            try:
                results.put((True, work()))
            except (auth.SetupError, search_api.SearchAPIError) as exc:
                results.put((False, str(exc)))
            except httpx.RequestError:
                results.put(
                    (
                        False,
                        "Не удалось связаться с Яндексом. Проверьте интернет-соединение.",
                    )
                )
            except Exception:  # noqa: BLE001 - never expose remote bodies or authorization codes
                results.put(
                    (False, "Не удалось проверить подключение. Повторите вход.")
                )

        def finish():
            try:
                ok, value = results.get_nowait()
            except Empty:
                root.after(100, finish)
                return
            if ok:
                done(value)
            else:
                retry()
                feedback.set(value)

        threading.Thread(target=worker, daemon=True).start()
        root.after(100, finish)

    def application():
        nonlocal session
        session = None
        code.set("")
        page(2, "Подготовьте приложение Яндекса")
        label(
            "Если приложение уже создано, откройте его настройки, проверьте права и вставьте тот же ClientID ниже."
        )
        ttk.Button(
            box,
            text="Мои приложения",
            command=lambda: open_page("https://oauth.yandex.ru/"),
        ).pack(anchor="w", pady=3)
        ttk.Button(
            box, text="Создать приложение", command=lambda: open_page(auth.REGISTER)
        ).pack(anchor="w", pady=3)
        label(
            "Укажите название Ya-Webmaster, выберите платформу «Веб-сервисы» и добавьте адрес для возврата (Redirect URI) первым в списке."
        )
        redirect = ttk.Entry(box, width=58)
        redirect.insert(0, auth.REDIRECT)
        redirect.configure(state="readonly")
        redirect.pack(fill="x")
        label(
            "В разделе «Доступ к данным» добавьте права "
            + ", ".join(auth.requested_scopes(selected(), management.get()))
            + ". Сохраните приложение и скопируйте ClientID из его карточки."
        )
        field("ClientID — публичный идентификатор приложения", client).focus_set()

        def start():
            nonlocal expected
            args = login.get(), selected(), client.get(), management.get()
            try:
                expected = auth.fingerprints(auth.stored_credentials(args[1]))
            except auth.SetupError as exc:
                feedback.set(str(exc))
                return
            except Exception:  # noqa: BLE001 - keyring messages are not suitable for the UI
                feedback.set(
                    "Откройте системное хранилище учётных данных и повторите попытку."
                )
                return
            existing = ", ".join(
                auth.NAMES[s] for s, digest in expected.items() if digest is not None
            )
            if existing and not messagebox.askyesno(
                "Заменить подключение?",
                f"Сейчас подключены: {existing}. После проверки сохранить выбранные права для аккаунта {args[0]}?",
                parent=root,
            ):
                return
            run_check(
                "Проверяем настройки приложения…",
                lambda: auth.begin(*args),
                authorized,
                application,
            )

        nav("Войти через Яндекс", start, choose)

    def authorized(value):
        nonlocal session
        session = value
        confirmation()
        open_page(session.url())

    def confirmation():
        page(3, "Введите код со страницы Яндекса")
        label(
            f"В браузере выберите {session.account}, подтвердите выбранные права и скопируйте код целиком. В коде могут быть буквы и цифры."
        )
        ttk.Button(
            box,
            text="Открыть страницу входа ещё раз",
            command=lambda: open_page(session.url()),
        ).pack(anchor="w", pady=6)
        field("Код подтверждения", code, "*").focus_set()
        label(
            "Мастер проверит владельца и доступ к выбранным сервисам. Токен сохранится в хранилище учётных данных этого компьютера."
        )

        def verify():
            try:
                entered = auth.confirmation_code(code.get())
            except auth.SetupError as exc:
                feedback.set(str(exc))
                return
            code.set("")
            run_check(
                "Проверяем аккаунт и доступ к сервисам…",
                lambda: auth.check_code(session, entered),
                save,
                confirmation,
            )

        nav("Проверить и подключить", verify, application)

    def save(token):
        # Runs on the UI thread only after a verified response; closing the window cancels saving.
        try:
            auth.save_checked(session.services, token, expected)
        except auth.SetupError as exc:
            choose()
            feedback.set(str(exc))
            return
        except Exception:  # noqa: BLE001 - never expose credentials from a storage backend exception
            confirmation()
            feedback.set(
                "Ошибка сохранения. Проверьте системное хранилище паролей и получите новый код."
            )
            return
        page(None, "Подключение проверено")
        label("Аккаунт: " + session.account)
        label(
            "Режим: " + ("чтение и управление" if session.manage else "только чтение")
        )
        for s in session.services:
            label(auth.NAMES[s] + " — чтение доступно")
        label(
            "Закройте мастер и вернитесь в чат. Теперь можно попросить проверить доступ."
        )
        ttk.Button(box, text="Готово", command=root.destroy).pack(anchor="e", pady=10)

    if service in ("wordstat", "search-api"):
        cloud_setup()
    else:
        choose()
    root.mainloop()
