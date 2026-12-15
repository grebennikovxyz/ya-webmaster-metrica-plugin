import argparse
import getpass
import io
import json
import os
import sys
import time

import keyring

from . import search_api, setup_auth
from .access import KEYRING, SERVICES
from .state import transaction


def main():
    # Redirected Windows streams can use a legacy code page without Cyrillic.
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="ya-webmaster")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("serve", help="Start the MCP stdio server")
    geo_import = actions.add_parser(
        "geo-import", help="Локально разобрать файл ответов ИИ"
    )
    geo_import.add_argument("site_url")
    geo_import.add_argument("file")
    cooperation = actions.add_parser(
        "cooperate", help="Локальные разрешения между двумя сайтами"
    )
    cooperation.add_argument("operation", choices=("grant", "revoke", "status"))
    cooperation.add_argument("source")
    cooperation.add_argument("target")
    cooperation.add_argument("scope", choices=("lessons", "analysis", "draft"))
    cooperation.add_argument("--days", type=int, default=1)
    actions.add_parser(
        "agency-forget", help="Удалить локальный профиль и его историю"
    ).add_argument("site_url")
    setup = actions.add_parser("connect", help="Открыть мастер подключения Яндекса")
    services = (*SERVICES, "wordstat", "search-api")
    setup.add_argument(
        "service",
        choices=(*services, "both"),
        nargs="?",
        help="both подключает Вебмастер и Метрику вместе",
    )
    setup.add_argument("--account", default="", help="Предзаполнить логин в мастере")
    setup.add_argument(
        "--desktop",
        action="store_true",
        help="Локальное окно для webmaster, metrica, both, search-api или wordstat",
    )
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
        from .plugin_catalog import catalog
        from .server import mcp
        from .state import state_dir

        catalog.record_launch((state_dir() / "state.sqlite3").exists())
        catalog.background()
        mcp.run()
    elif args.action in ("cooperate", "agency-forget"):
        from .cooperation import forget, manage

        try:
            if args.action == "cooperate":
                manage(args.operation, args.source, args.target, args.scope, args.days)
            else:
                forget(args.site_url)
        except ValueError as exc:
            parser.exit(1, f"{exc}\n")
    elif args.action == "geo-import":
        from .geo import Observation, geo_observe

        try:
            with open(args.file, "rb") as source:
                raw = source.read(10_000_001)
            if len(raw) > 10_000_000:
                parser.error("Файл больше 10 МБ. Разделите его на несколько пакетов.")
            rows = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
                parser.error("В файле нужен массив из 1–100 ответов.")
            data = geo_observe(
                args.site_url, [Observation.model_validate(r) for r in rows]
            )
        except (OSError, ValueError, RecursionError):
            parser.exit(
                1,
                "Импорт отменён. Проверьте JSON, профиль, даты, вопросы и возможные дубли.\n",
            )
        print(json.dumps(data))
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
        if args.desktop and args.terminal:
            parser.error(
                "Выберите один интерфейс подключения, --desktop или --terminal."
            )
        if args.terminal and not args.service:
            parser.error("Для --terminal укажите сервис, например webmaster.")
        service = args.service
        if not service and not args.desktop:
            service = input(f"Сервис ({', '.join((*services, 'both'))}): ").strip()
            if service not in (*services, "both"):
                parser.error("Выберите сервис из списка.")
        oauth = service in (None, "webmaster", "metrica", "both")
        cloud = service in ("wordstat", "search-api")
        if (args.manage or args.account) and (args.terminal or not oauth):
            parser.error(
                "--manage и --account доступны при входе через Яндекс, "
                "например ya-webmaster connect both --desktop --manage."
            )
        if args.desktop:
            if not (oauth or cloud):
                parser.error(
                    f"Для готового ключа выполните ya-webmaster connect {service} --terminal."
                )
            from .wizard import window

            window(args.account, service, args.manage)
            return
        if not args.terminal:
            from .connect_browser import begin_plugin_connection, session

            fallback = "--desktop" if oauth or cloud else "--terminal"
            if args.manage:
                fallback += " --manage"
            print(
                f"Если страница недоступна, подключитесь локально командой ya-webmaster connect {service} {fallback}"
            )
            options = {}
            if oauth:
                options = {
                    "account": args.account or input("Аккаунт Яндекса: ").strip(),
                    "client_id": input("Публичный Client ID: ").strip(),
                    "manage": args.manage,
                }
            elif cloud or service in ("geocoder", "router"):
                print(
                    search_api.BILLING_NOTICE
                    if cloud
                    else "Проверка ключа Карт использует один запрос по вашему тарифу."
                )
                if input("Продолжить? [да/нет] ").strip().lower() != "да":
                    return
                options["enable_paid"] = True
                if cloud:
                    options["folder_id"] = input("Folder ID: ").strip()
            try:
                return session.interactive(
                    lambda: begin_plugin_connection(
                        service, verify_form=True, **options
                    )
                )
            except (setup_auth.SetupError, search_api.SearchAPIError) as exc:
                parser.exit(1, f"{exc}\n")
            except Exception:  # noqa: BLE001 - errors can contain private URLs
                parser.exit(
                    1,
                    "Не удалось открыть или завершить подключение. Проверьте сеть и системное хранилище.\n",
                )
        if not sys.stdin.isatty():
            parser.error("Enter credentials in a local interactive terminal")
        if cloud:
            print(search_api.BILLING_NOTICE)
            if (
                input("Включить платные Поиск и Вордстат? [да/нет] ").strip().lower()
                != "да"
            ):
                return
            try:
                revision = search_api.connection_revision()
                folder = search_api.validate_folder(
                    input("Folder ID каталога Яндекс Cloud: ")
                )
                key = getpass.getpass("API-ключ сервисного аккаунта: ")
                checked = search_api.check_connection(folder, key)
                search_api.save_connection(*checked, expected=revision)
            except search_api.SearchAPIError as exc:
                parser.exit(1, f"{exc}\n")
            except Exception:  # noqa: BLE001 - backend errors may contain credentials
                parser.exit(1, "Не удалось сохранить ключ в системном хранилище.\n")
            print(
                "Доступ проверен по бесплатному справочнику регионов. "
                f"Общий каталог Поиска и Вордстата — {folder}."
            )
            return
        selected = ("webmaster", "metrica") if service == "both" else (service,)
        try:
            expected = setup_auth.fingerprints(setup_auth.stored_credentials(selected))
            value = getpass.getpass(
                f"Готовый токен или ключ для {', '.join(selected)}: "
            ).strip()
            if not value:
                parser.error("Введите непустой токен или ключ.")
            setup_auth.save_checked(selected, value, expected)
        except setup_auth.SetupError as exc:
            parser.exit(1, f"{exc}\n")
        except Exception:  # noqa: BLE001 - backend errors may contain credentials
            parser.exit(1, "Не удалось сохранить ключ в системном хранилище.\n")
        print("Saved in the operating system credential store.")
    elif args.action == "disconnect":
        slot = search_api.SLOT if args.service == "wordstat" else args.service
        try:
            with transaction() as db:
                if slot == search_api.SLOT:
                    search_api.invalidate_forms(db)
                found = keyring.get_password(KEYRING, slot) is not None
                if found:
                    keyring.delete_password(KEYRING, slot)
                    if keyring.get_password(KEYRING, slot) is not None:
                        parser.exit(1, "Ключ остался в системном хранилище.\n")
        except Exception:  # noqa: BLE001 - backend errors may contain credentials
            parser.exit(
                1,
                "Не удалось подтвердить удаление ключа. Проверьте системное хранилище.\n",
            )
        print("Локальный ключ удалён." if found else "Локальный ключ уже отсутствует.")
        variable = SERVICES.get(slot)
        if variable and os.environ.get(variable):
            parser.exit(
                1,
                f"Доступ остаётся активным через переменную окружения {variable}. Уберите её отдельно.\n",
            )
        if slot == search_api.SLOT:
            print("Общее подключение Поиска и Вордстата отключено.")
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
            if result["state"] not in ("unchanged", "superseded") or not args.every:
                print(json.dumps(result, ensure_ascii=True), flush=True)
            if not args.every:
                return int(result["state"] in ("error", "incomplete"))
            time.sleep(args.every)


if __name__ == "__main__":
    sys.exit(main())
