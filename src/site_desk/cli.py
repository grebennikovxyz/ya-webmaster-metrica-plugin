import argparse
import getpass
import json
import sys
import time

import keyring
from keyring.errors import PasswordDeleteError

from . import search_api
from .access import KEYRING, SERVICES
from .state import transaction


def main():
    parser = argparse.ArgumentParser(prog="ya-webmaster")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("serve", help="Start the MCP stdio server")
    setup = actions.add_parser("connect", help="Открыть мастер подключения Яндекса")
    services = (*SERVICES, "wordstat", "search-api")
    setup.add_argument("service", choices=services, nargs="?")
    setup.add_argument("--account", default="", help="Предзаполнить логин в мастере")
    setup.add_argument("--desktop", action="store_true", help="Открыть прежний локальный мастер Tk")
    setup.add_argument(
        "--manage",
        action="store_true",
        help="Выбрать в мастере права на чтение и управление",
    )
    setup.add_argument(
        "--terminal", action="store_true", help="Ввести готовый ключ выбранного сервиса"
    )
    actions.add_parser("disconnect").add_argument("service", choices=services)
    search = actions.add_parser("search", help="Один платный запрос в поиск Яндекса")
    search.add_argument("query", help="Поисковый запрос")
    search.add_argument("--site", help="URL проверяемого сайта")
    search.add_argument(
        "--region", type=int, help="Код региона Яндекса, для Москвы 213"
    )
    search.add_argument(
        "--limit", type=int, default=10, help="Глубина проверки от 1 до 100"
    )
    search.add_argument(
        "--within-site", action="store_true", help="Искать только на выбранном сайте"
    )
    watch = actions.add_parser(
        "watch", help="Print a baseline or changes as JSON lines"
    )
    watch.add_argument("site_url")
    watch.add_argument("--host-id")
    watch.add_argument("--counter-id", type=int)
    watch.add_argument(
        "--every",
        type=int,
        metavar="SECONDS",
        help="Repeat until stopped, at least 60 seconds",
    )
    args = parser.parse_args()
    if args.action == "serve":
        from .server import mcp

        from .plugin_catalog import catalog

        from .state import state_dir
        catalog.record_launch((state_dir() / "state.sqlite3").exists())
        catalog.background()
        mcp.run()
    elif args.action == "search":
        from pydantic import validate_call

        try:
            data = validate_call(search_api.yandex_web_search)(
                args.query, args.site, args.region, args.limit, args.within_site
            )
        except ValueError as exc:
            parser.exit(1, f"{exc}\n")
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif args.action == "connect":
        if args.desktop:
            if args.terminal:
                parser.error("Выберите один интерфейс подключения.")
            from .wizard import window
            window(args.account, args.service, args.manage)
            return
        if args.manage and (
            args.terminal or args.service not in (None, "webmaster", "metrica")
        ):
            parser.error(
                "--manage применяется в графическом мастере Вебмастера и Метрики."
            )
        if not args.terminal:
            from .connect_browser import begin_plugin_connection, session
            service = args.service or input("Сервис (webmaster, metrica, both, search-api, wordstat, geocoder, router, indexnow): ").strip()
            if service not in (*services, "both"):
                parser.error("Выберите сервис из списка.")
            options = {}
            if service in ("webmaster", "metrica", "both"):
                options = {"account":args.account or input("Аккаунт Яндекса: ").strip(),
                           "client_id":input("Публичный Client ID: ").strip(), "manage":args.manage}
            elif service in ("search-api", "wordstat", "geocoder", "router"):
                print(search_api.BILLING if service in ("search-api","wordstat") else "Проверка ключа Карт использует один запрос по вашему тарифу.")
                if input("Продолжить? [да/нет] ").strip().lower() != "да":
                    return
                options["enable_paid"] = True
                if service in ("search-api","wordstat"):
                    options["folder_id"] = input("Folder ID: ").strip()
            session.interactive(lambda: begin_plugin_connection(service, **options))
            return
        if not args.service:
            parser.error("Для --terminal укажите сервис, например webmaster.")
        if not sys.stdin.isatty():
            parser.error("Enter credentials in a local interactive terminal")
        if args.service in ("wordstat", "search-api"):
            print(search_api.BILLING)
            print(f"Тариф Яндекса — {search_api.PRICING}")
            if (
                input("Включить платные Поиск и Вордстат? [да/нет] ").strip().lower()
                != "да"
            ):
                return
            folder = input("Folder ID каталога Яндекс Cloud: ")
            key = getpass.getpass("API-ключ сервисного аккаунта: ")
            try:
                search_api.save_connection(*search_api.check_connection(folder, key))
            except search_api.SearchAPIError as exc:
                parser.exit(1, f"{exc}\n")
            print(
                "Доступ проверен по бесплатному справочнику регионов. Настройки Поиска и Вордстата сохранены."
            )
            return
        value = getpass.getpass(f"{args.service} credential: ").strip()
        if not value:
            parser.error("Empty credential")
        with transaction():
            keyring.set_password(KEYRING, args.service, value)
        print("Saved in the operating system credential store.")
    elif args.action == "disconnect":
        try:
            with transaction():
                keyring.delete_password(
                    KEYRING,
                    search_api.SLOT if args.service == "wordstat" else args.service,
                )
        except PasswordDeleteError:
            pass
        print(
            "Local credential removed. If an environment override is in use, unset it separately."
        )
    else:
        from .watch import check

        if args.every is not None and args.every < 60:
            parser.error("--every must be at least 60")
        while True:
            try:
                result = check(args.site_url, args.host_id, args.counter_id)
            except Exception as exc:  # noqa: BLE001 - one failed poll must not stop the scheduler
                # Avoid printing request URLs containing keys.
                result = {
                    "state": "error",
                    "error": str(exc)
                    if isinstance(exc, ValueError)
                    else type(exc).__name__,
                }
            if result["state"] != "unchanged" or not args.every:
                print(json.dumps(result, ensure_ascii=True), flush=True)
            if not args.every:
                return int(result["state"] in ("error", "incomplete"))
            time.sleep(args.every)


if __name__ == "__main__":
    sys.exit(main())
