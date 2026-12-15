#!/usr/bin/env python3
# Версия: v1.10
"""
Загружает одно видео из локальной папки в RuTube Studio.

Логика одного запуска:
  1. Берёт самый старый файл по mtime из source_dir.
  2. Определяет тип через ffprobe: Shorts (вертикальное, 2–180 с) или Видео.
  3. Открывает RuTube Studio в headless-браузере с постоянным профилем.
  4. Проверяет студию по aria-label аватара. Если открыта другая —
     переключает через меню аватара на студию из конфига.
  5. Загружает файл, ставит название из имени файла.
     Если рядом есть .txt с тем же именем — добавляет его текст
     к автошаблону описания RuTube (сверху, через пустую строку).
  6. Читает первый экран «Запланированные» в нужном разделе,
     находит ближайший свободный день начиная с завтра, ставит publish_hour МСК.
  7. Кликает «Запланировать», ждёт закрытия окна.
  8. Поллингом проверяет, что карточка с названием появилась в разделе
     «Видео» или «Shorts», в фильтре «Все» или «Запланированные».
  9. При успехе переносит файл в archive_dir (вместе с .txt, если был),
     иначе — в failed_dir.

Режим --login:
  Открывает видимый браузер с тем же профилем для ручного входа
  в RuTube Studio. Пользователь логинится, при необходимости
  переключается на нужную студию, нажимает Enter в терминале.
  Сессия сохраняется в browser_profile/.

Коды выхода:
  0 — успешно загружено и перенесено в архив (или --login завершён);
  1 — ошибка (конфиг, ffprobe, браузер, проверка успеха и т. п.);
  2 — нет подходящих файлов в папке (не ошибка, cron может игнорировать).

Запуск:
  python3 python-rutube-uploader.py [--config PATH] [--debug]
  python3 python-rutube-uploader.py --login
"""

import argparse
import configparser
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPT_LOG_NAME = "uploader.log"
DRIVER_NAMES = ("chromedriver", "yandexdriver")
DEFAULT_BROWSER_BINARY = "/usr/bin/chromium"
DEFAULT_PAGE_LOAD_TIMEOUT = 60
DEFAULT_WAIT_TIMEOUT = 60
DEFAULT_UPLOAD_TIMEOUT = 300
DEFAULT_PUBLISH_HOUR = 9
VISIBLE_CARDS_LIMIT = 24
VERIFY_POLL_INTERVAL = 5
STUDIO_URL_VIDEOS = "https://studio.rutube.ru/videos"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

# Описание: лимит RuTube 5000 символов; разделитель — пустая строка.
MAX_DESCRIPTION_LENGTH = 5000
DESCRIPTION_SEPARATOR = "\n\n"

# Заполняются в run() из конфига.
_WAIT_TIMEOUT = DEFAULT_WAIT_TIMEOUT
_UPLOAD_TIMEOUT = DEFAULT_UPLOAD_TIMEOUT

# --- Селекторы ---
SEL_HEADER_ADD_BUTTON = (By.CSS_SELECTOR, "button[data-testid='header-add-button']")
SEL_AVATAR_BUTTON = (By.CSS_SELECTOR, "button[class*='avatarButton']")
SEL_CURRENT_STUDIO_AVATAR = (
    By.CSS_SELECTOR,
    "button[class*='avatarButton'] div[role='img'][aria-label]",
)
SEL_STUDIO_CARD = (
    By.XPATH,
    "//div[contains(@class, 'card__vl-header-user-roles-v2-module')]",
)
SEL_FILE_INPUT = (By.CSS_SELECTOR, "[data-testid='upload-video-popup'] input[type='file']")
SEL_EDITOR_DIALOG = (By.CSS_SELECTOR, "[data-testid='video-editor-layout']")
SEL_TITLE_INPUT = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] input[name='title']")
SEL_DESCRIPTION_TEXTAREA = (
    By.CSS_SELECTOR,
    "[data-testid='video-editor-layout'] textarea[name='description']",
)
SEL_RADIO_DELAYED = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] input[type='radio'][value='delayed']")
SEL_SUBMIT_BUTTON = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] button[type='submit']")
SEL_DAY = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] div[role='spinbutton'][aria-valuemin='1'][aria-valuemax='31']")
SEL_MONTH = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] div[role='spinbutton'][aria-valuemin='1'][aria-valuemax='12']")
SEL_YEAR = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] div[role='spinbutton'][aria-valuemin='1'][aria-valuemax='9999']")
SEL_HOUR = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] div[role='spinbutton'][aria-valuemin='0'][aria-valuemax='23']")
SEL_MINUTE = (By.CSS_SELECTOR, "[data-testid='video-editor-layout'] div[role='spinbutton'][aria-valuemin='0'][aria-valuemax='59']")
SEL_TAB_SHORTS = (By.XPATH, "//*[@role='tab'][contains(normalize-space(.), 'Shorts')]")
SEL_TAB_VIDEO = (By.XPATH, "//*[@role='tab'][contains(normalize-space(.), 'Видео')]")
SEL_CARD_TITLE_LINK = (By.XPATH, "//a[contains(@class, 'title__vl-card-horizontal-module')]")


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

def load_config(config_path: Path) -> configparser.ConfigParser:
    """Загружает и валидирует конфиг."""
    config = configparser.ConfigParser()
    if not config.read(str(config_path), encoding="utf-8"):
        logging.error("Файл конфига не найден: %s", config_path)
        sys.exit(1)

    if "upload" not in config:
        logging.error("В конфиге отсутствует секция [upload]")
        sys.exit(1)

    for key in ("source_dir", "archive_dir", "failed_dir", "studio_name"):
        if not config.get("upload", key, fallback="").strip():
            logging.error("В секции [upload] не задан '%s'", key)
            sys.exit(1)

    return config


def resolve_path(raw: str) -> Path:
    """Приводит путь из конфига к абсолютному относительно папки скрипта."""
    p = Path(raw)
    if not p.is_absolute():
        p = SCRIPT_DIR / p
    return p


# ---------------------------------------------------------------------------
# Выбор файла
# ---------------------------------------------------------------------------

def find_oldest_video(source_dir: Path, extensions: set[str]) -> Path | None:
    """Возвращает самый старый видеофайл по mtime или None, если файлов нет."""
    if not source_dir.is_dir():
        logging.error("Папка с видео не найдена: %s", source_dir)
        return None

    candidates = []
    for entry in source_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in extensions:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError as exc:
            logging.warning("Не удалось получить mtime %s: %s", entry.name, exc)
            continue
        candidates.append((mtime, entry))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


# ---------------------------------------------------------------------------
# Описание видео (.txt рядом с видео)
# ---------------------------------------------------------------------------

def find_description_file(video_path: Path) -> Path | None:
    """Ищет .txt с тем же именем (без расширения), что у видео, в той же папке.

    Расширение .txt — регистронезависимо (проверяются .txt и .TXT).
    """
    for ext in (".txt", ".TXT"):
        candidate = video_path.with_suffix(ext)
        if candidate.is_file():
            return candidate
    return None


def read_description(video_path: Path) -> str | None:
    """Читает описание из .txt-файла рядом с видео.

    Возвращает None, если:
    - файла нет;
    - файл пуст (только пробелы/переводы строк);
    - файл не удалось прочитать или декодировать.
    """
    desc_path = find_description_file(video_path)
    if desc_path is None:
        return None

    try:
        text = desc_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        logging.warning("Не удалось прочитать описание %s: %s", desc_path.name, exc)
        return None

    # Нормализуем переводы строк и убираем пустые края
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        logging.info("Файл описания пуст: %s", desc_path.name)
        return None

    logging.info("Описание прочитано: %s (%d символов)", desc_path.name, len(text))
    return text


def build_final_description(our_desc: str, template: str) -> str:
    """Склеивает наше описание с автошаблоном RuTube.

    Наше описание идёт сверху, шаблон снизу, между ними — пустая строка.
    Если суммарная длина превышает лимит RuTube, наше описание обрезается.
    """
    if not our_desc:
        return template

    if not template:
        if len(our_desc) > MAX_DESCRIPTION_LENGTH:
            logging.warning(
                "Описание (%d символов) обрезано до %d (лимит RuTube)",
                len(our_desc), MAX_DESCRIPTION_LENGTH,
            )
            return our_desc[:MAX_DESCRIPTION_LENGTH].rstrip()
        return our_desc

    available = MAX_DESCRIPTION_LENGTH - len(template) - len(DESCRIPTION_SEPARATOR)
    if available <= 0:
        logging.warning(
            "Шаблон RuTube занимает %d символов — места для нашего описания нет",
            len(template),
        )
        return template

    our_part = our_desc
    if len(our_part) > available:
        logging.warning(
            "Наше описание (%d символов) обрезано до %d (лимит %d, шаблон %d)",
            len(our_desc), available, MAX_DESCRIPTION_LENGTH, len(template),
        )
        our_part = our_desc[:available].rstrip()

    return our_part + DESCRIPTION_SEPARATOR + template


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------

def probe_video(video_path: Path, ffprobe_path: str | None) -> dict:
    """Возвращает {'width', 'height', 'duration'} или пустой dict при ошибке."""
    exe = ffprobe_path or "ffprobe"
    cmd = [
        exe, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-show_entries", "format=duration",
        "-of", "json",
        str(video_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        logging.error("ffprobe не найден. Установите ffmpeg или задайте ffprobe_path.")
        return {}
    except subprocess.TimeoutExpired:
        logging.error("ffprobe не ответил за 30 секунд: %s", video_path)
        return {}

    if result.returncode != 0:
        logging.error("ffprobe вернул код %d: %s", result.returncode, result.stderr.strip())
        return {}

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        logging.error("ffprobe вернул не JSON: %s", exc)
        return {}

    streams = data.get("streams") or []
    if not streams:
        logging.error("ffprobe не нашёл видеопоток: %s", video_path)
        return {}

    width = int(streams[0].get("width") or 0)
    height = int(streams[0].get("height") or 0)
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (ValueError, TypeError):
        duration = 0.0

    if width <= 0 or height <= 0 or duration <= 0:
        logging.error("ffprobe вернул некорректные данные: %s", data)
        return {}

    return {"width": width, "height": height, "duration": duration}


def detect_type(info: dict) -> str:
    """Возвращает 'shorts' или 'video' по официальным критериям RuTube."""
    if info["height"] > info["width"] and 2.0 <= info["duration"] <= 180.0:
        return "shorts"
    return "video"


# ---------------------------------------------------------------------------
# Браузер
# ---------------------------------------------------------------------------

def resolve_driver_path(config: configparser.ConfigParser) -> str | None:
    """Ищет драйвер в папке скрипта, затем в конфиге, затем Selenium Manager."""
    for name in DRIVER_NAMES:
        candidate = SCRIPT_DIR / name
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
            return str(candidate)
    from_config = config.get("browser", "driver_path", fallback="").strip()
    return from_config or None


def build_driver(config: configparser.ConfigParser, debug: bool) -> webdriver.Chrome:
    """Создаёт Chromium с постоянным профилем. В debug — видимый."""
    options = Options()
    options.binary_location = config.get(
        "browser", "browser_binary", fallback=DEFAULT_BROWSER_BINARY
    ).strip()

    if not debug:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument(f"user-agent={USER_AGENT}")

    profile_raw = config.get("browser", "profile_dir", fallback="browser_profile").strip()
    profile_path = resolve_path(profile_raw)
    profile_path.mkdir(parents=True, exist_ok=True)
    options.add_argument(f"--user-data-dir={profile_path}")
    logging.info("Профиль браузера: %s", profile_path)

    service = Service(executable_path=resolve_driver_path(config))
    driver = webdriver.Chrome(service=service, options=options)
    driver.set_page_load_timeout(DEFAULT_PAGE_LOAD_TIMEOUT)
    return driver


# ---------------------------------------------------------------------------
# Утилиты поиска и кликов
# ---------------------------------------------------------------------------

def wait_any(driver: webdriver.Chrome, selector: tuple, timeout: int | None = None):
    """Ждёт появления элемента. По умолчанию — _WAIT_TIMEOUT из конфига."""
    if timeout is None:
        timeout = _WAIT_TIMEOUT
    return WebDriverWait(driver, timeout).until(
        EC.presence_of_element_located(selector)
    )


def find_visible_by_text(driver: webdriver.Chrome, text: str, timeout: int | None = None):
    """Ждёт появления видимого элемента с точным текстом (normalize-space)."""
    if timeout is None:
        timeout = _WAIT_TIMEOUT
    xpath = f"//*[normalize-space()='{text}']"

    def _cond(d):
        for el in d.find_elements(By.XPATH, xpath):
            try:
                if el.is_displayed():
                    return el
            except Exception:
                continue
        return False

    return WebDriverWait(driver, timeout).until(_cond)


def js_click(driver: webdriver.Chrome, elem) -> None:
    """Клик по элементу через JS — обходит перекрытия и opacity."""
    driver.execute_script("arguments[0].click();", elem)


def safe_click(driver: webdriver.Chrome, elem) -> None:
    """Обычный клик; при перехвате — JS-клик."""
    try:
        elem.click()
    except WebDriverException:
        js_click(driver, elem)


# ---------------------------------------------------------------------------
# Шаги сценария
# ---------------------------------------------------------------------------

def read_current_studio(driver: webdriver.Chrome) -> str:
    """Возвращает aria-label аватара в шапке (текущая студия) или ''."""
    try:
        avatar = WebDriverWait(driver, 20).until(
            EC.presence_of_element_located(SEL_CURRENT_STUDIO_AVATAR)
        )
        return (avatar.get_attribute("aria-label") or "").strip()
    except (TimeoutException, NoSuchElementException):
        logging.error("Не удалось прочитать aria-label аватара в шапке.")
        return ""


def switch_studio(driver: webdriver.Chrome, expected: str) -> bool:
    """Открывает меню аватара, находит карточку студии и кликает по ней."""
    logging.info("Переключаюсь на студию %r", expected)

    try:
        avatar_btn = WebDriverWait(driver, 20).until(
            EC.element_to_be_clickable(SEL_AVATAR_BUTTON)
        )
        avatar_btn.click()
        logging.info("Меню аватара открыто")
    except (TimeoutException, NoSuchElementException) as exc:
        logging.error("Не удалось открыть меню аватара: %s", exc)
        return False

    try:
        cards = WebDriverWait(driver, 20).until(
            EC.presence_of_all_elements_located(SEL_STUDIO_CARD)
        )
    except TimeoutException:
        logging.error("Карточки студий не появились за 20 с.")
        try:
            btn = driver.find_element(*SEL_AVATAR_BUTTON)
            parent_html = driver.execute_script(
                "return arguments[0].parentElement.outerHTML;", btn
            ) or ""
        except Exception:
            parent_html = ""
        if len(parent_html) > 2000:
            parent_html = parent_html[:2000] + "... [обрезано]"
        logging.error("HTML вокруг кнопки аватара:\n%s", parent_html)
        try:
            driver.find_element(By.TAG_NAME, "body").click()
        except Exception:
            pass
        return False

    logging.info("Найдено карточек студий: %d", len(cards))

    target_card = None
    names = []
    for card in cards:
        try:
            avatar = card.find_element(By.CSS_SELECTOR, "div[role='img'][aria-label]")
            name = (avatar.get_attribute("aria-label") or "").strip()
        except (NoSuchElementException, StaleElementReferenceException):
            continue
        names.append(name)
        if name == expected:
            target_card = card
            break

    if target_card is None:
        logging.error(
            "Студия %r не найдена среди карточек. Доступные: %s",
            expected, names,
        )
        try:
            driver.find_element(By.TAG_NAME, "body").click()
        except Exception:
            pass
        return False

    safe_click(driver, target_card)
    logging.info("Клик по карточке студии %r выполнен", expected)

    try:
        WebDriverWait(driver, 15).until(
            EC.invisibility_of_element_located(SEL_STUDIO_CARD)
        )
        logging.info("Меню закрылось после клика")
    except TimeoutException:
        logging.warning("Меню не закрылось за 15 с — перезагружаем страницу принудительно")

    time.sleep(1.5)
    driver.get(STUDIO_URL_VIDEOS)
    time.sleep(3)

    current = read_current_studio(driver)
    if current == expected:
        logging.info("Студия успешно переключена на %r", expected)
        return True

    logging.error(
        "После переключения студия = %r, ожидалась %r.",
        current, expected,
    )
    return False


def ensure_studio(driver: webdriver.Chrome, expected: str) -> bool:
    """Проверяет студию и при необходимости переключает."""
    current = read_current_studio(driver)
    logging.info("Текущая студия по данным страницы: %r", current)

    if current == expected:
        logging.info("Студия уже открыта, переключение не требуется.")
        return True

    logging.info("Текущая студия не совпадает с ожидаемой, переключаю.")
    if switch_studio(driver, expected):
        return True

    logging.error(
        "Не удалось переключиться на %r. "
        "Проверьте название в конфиге или откройте браузер вручную (--login).",
        expected,
    )
    return False


def click_upload(driver: webdriver.Chrome):
    """Кликает «Добавить» и пункт загрузки видео в выпавшем меню."""
    add_btn = wait_any(driver, SEL_HEADER_ADD_BUTTON)
    safe_click(driver, add_btn)
    logging.info("Клик по «Добавить»")

    upload_item = WebDriverWait(driver, _WAIT_TIMEOUT).until(
        EC.element_to_be_clickable((
            By.XPATH,
            "//*[@role='menuitem'][contains(normalize-space(.), 'Загрузить')]",
        ))
    )
    safe_click(driver, upload_item)
    logging.info("Клик по пункту «Загрузить»")


def upload_file(driver: webdriver.Chrome, path: Path):
    """Передаёт путь к файлу в input[type=file] (работает для скрытых полей)."""
    file_input = wait_any(driver, SEL_FILE_INPUT)
    file_input.send_keys(str(path))
    logging.info("Файл отправлен в поле ввода: %s", path.name)


def wait_editor(driver: webdriver.Chrome):
    """Ждёт открытия модального окна редактора видео."""
    wait_any(driver, SEL_EDITOR_DIALOG)
    wait_any(driver, SEL_TITLE_INPUT)
    logging.info("Форма редактора открыта")


def set_title(driver: webdriver.Chrome, title: str):
    """Явно устанавливает название (перезаписывает автоподстановку RuTube)."""
    title_input = wait_any(driver, SEL_TITLE_INPUT)
    safe_click(driver, title_input)
    title_input.send_keys(Keys.CONTROL, "a")
    title_input.send_keys(Keys.DELETE)
    title_input.send_keys(title)
    logging.info("Название установлено: %r", title)


def get_description_template(driver: webdriver.Chrome, timeout: float = 3.0) -> str:
    """Ждёт появления автошаблона в поле описания и возвращает его.

    RuTube подставляет шаблон из настроек канала при открытии формы.
    Если за timeout шаблон так и не появился — возвращает то, что есть
    (пустую строку, если ничего).
    """
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            textarea = driver.find_element(*SEL_DESCRIPTION_TEXTAREA)
            value = driver.execute_script("return arguments[0].value || '';", textarea) or ""
            last = value
            if value:
                return value
        except (NoSuchElementException, WebDriverException):
            pass
        time.sleep(0.2)
    return last


def set_description(driver: webdriver.Chrome, new_value: str) -> bool:
    """Устанавливает описание в поле textarea[name='description'].

    Пробует через JS с React-совместимым событием (быстро, работает с
    контролируемыми компонентами). При неудаче — через send_keys.
    Возвращает True при подтверждённой установке.
    """
    try:
        textarea = wait_any(driver, SEL_DESCRIPTION_TEXTAREA, timeout=10)
    except TimeoutException:
        logging.error("Поле описания не найдено в форме редактора")
        return False

    # Попытка 1: JS с native setter + input event
    try:
        driver.execute_script(
            """
            var el = arguments[0];
            var val = arguments[1];
            var proto = window.HTMLTextAreaElement.prototype;
            var setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            setter.call(el, val);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            """,
            textarea, new_value,
        )
        time.sleep(0.3)
        actual = driver.execute_script("return arguments[0].value || '';", textarea) or ""
        if actual == new_value:
            logging.info("Описание установлено через JS (%d символов)", len(new_value))
            return True
        logging.warning(
            "JS-установка описания не подтвердилась (получено %d, ожидалось %d)",
            len(actual), len(new_value),
        )
    except WebDriverException as exc:
        logging.warning("JS-установка описания не сработала: %s", exc)

    # Попытка 2: send_keys
    try:
        logging.info("Пробую установить описание через send_keys...")
        safe_click(driver, textarea)
        time.sleep(0.2)
        textarea.send_keys(Keys.CONTROL, "a")
        time.sleep(0.2)
        textarea.send_keys(Keys.DELETE)
        time.sleep(0.2)
        textarea.send_keys(new_value)
        time.sleep(0.5)
        actual = driver.execute_script("return arguments[0].value || '';", textarea) or ""
        if actual == new_value:
            logging.info("Описание установлено через send_keys (%d символов)", len(new_value))
            return True
        logging.warning(
            "send_keys-установка описания не подтвердилась (получено %d, ожидалось %d)",
            len(actual), len(new_value),
        )
    except WebDriverException as exc:
        logging.error("send_keys-установка описания не сработала: %s", exc)

    return False


def apply_description(driver: webdriver.Chrome, our_desc: str) -> None:
    """Добавляет наше описание к автошаблону RuTube (сверху, через пустую строку)."""
    template = get_description_template(driver)
    logging.info("Автошаблон RuTube: %d символов", len(template))

    final = build_final_description(our_desc, template)
    if final == template:
        logging.info("Итоговое описание совпадает с шаблоном — поле не трогаю")
        return

    ok = set_description(driver, final)
    if ok:
        logging.info(
            "Описание установлено: наше %d + шаблон %d = %d символов",
            len(our_desc), len(template), len(final),
        )
    else:
        logging.warning(
            "Не удалось установить описание — RuTube останется с автошаблоном"
        )


def click_filter_by_text(driver: webdriver.Chrome, text: str, timeout: int | None = None) -> bool:
    """Кликает фильтр по его видимому тексту. Возвращает True при успехе."""
    try:
        elem = find_visible_by_text(driver, text, timeout=timeout or _WAIT_TIMEOUT)
    except TimeoutException:
        logging.warning("Фильтр %r не найден за %d с.", text, timeout or _WAIT_TIMEOUT)
        return False
    safe_click(driver, elem)
    time.sleep(1.2)
    logging.info("Фильтр %r применён", text)
    return True


def read_first_screen_dates(driver: webdriver.Chrome) -> set:
    """Возвращает множество дат (date) из видимых карточек первого экрана."""
    try:
        WebDriverWait(driver, _WAIT_TIMEOUT).until(
            EC.presence_of_element_located(SEL_CARD_TITLE_LINK)
        )
    except TimeoutException:
        logging.info("Карточек на экране нет — считаем список пустым.")
        return set()

    import re
    date_re = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
    dates = set()

    page = driver.find_element(By.TAG_NAME, "body")
    for node in page.find_elements(By.XPATH, ".//*[contains(text(), 'МСК') or contains(text(), 'Запланировано')]"):
        try:
            if not node.is_displayed():
                continue
            text = node.text or ""
        except Exception:
            continue
        for m in date_re.finditer(text):
            try:
                dates.add(datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date())
            except ValueError:
                continue
    logging.info("Даты, видимые на первом экране: %s", sorted(dates))
    return dates


def find_free_day(occupied: set) -> datetime.date:
    """Возвращает ближайший свободный день начиная с завтра."""
    today_msk = datetime.now(MOSCOW_TZ).date()
    candidate = today_msk + timedelta(days=1)
    while candidate in occupied:
        candidate += timedelta(days=1)
    return candidate


def open_tab(driver: webdriver.Chrome, kind: str):
    """Переключает вкладку Видео/Shorts по её тексту."""
    selector = SEL_TAB_SHORTS if kind == "shorts" else SEL_TAB_VIDEO
    tab = wait_any(driver, selector)
    safe_click(driver, tab)
    time.sleep(1.5)
    logging.info("Открыта вкладка: %s", kind)


def fill_schedule(driver: webdriver.Chrome, target: datetime):
    """Выбирает «Запланировать» и заполняет дату/время."""
    try:
        radio = wait_any(driver, SEL_RADIO_DELAYED, timeout=15)
    except TimeoutException:
        logging.error("Радиокнопка «Запланировать» не найдена")
        raise

    clicked = False
    try:
        if radio.is_selected():
            logging.info("Радиокнопка «Запланировать» уже отмечена")
            clicked = True
    except WebDriverException:
        pass

    if not clicked:
        try:
            js_click(driver, radio)
            time.sleep(0.4)
            if radio.is_selected():
                logging.info("Радиокнопка «Запланировать» нажата (JS-клик)")
                clicked = True
        except WebDriverException as exc:
            logging.warning("JS-клик по radio не сработал: %s", exc)

    if not clicked:
        try:
            label_text = find_visible_by_text(driver, "Запланировать", timeout=10)
            js_click(driver, label_text)
            time.sleep(0.4)
            radio = driver.find_element(*SEL_RADIO_DELAYED)
            if radio.is_selected():
                logging.info("Радиокнопка «Запланировать» нажата (клик по тексту)")
                clicked = True
        except (TimeoutException, NoSuchElementException) as exc:
            logging.warning("Клик по тексту «Запланировать» не сработал: %s", exc)

    if not clicked:
        logging.warning("Радиокнопка не подтвердилась как selected — ждём поля даты")

    day_el = wait_any(driver, SEL_DAY)
    month_el = driver.find_element(*SEL_MONTH)
    year_el = driver.find_element(*SEL_YEAR)
    hour_el = driver.find_element(*SEL_HOUR)
    minute_el = driver.find_element(*SEL_MINUTE)

    values = [
        (day_el, f"{target.day:02d}"),
        (month_el, f"{target.month:02d}"),
        (year_el, str(target.year)),
        (hour_el, f"{target.hour:02d}"),
        (minute_el, f"{target.minute:02d}"),
    ]
    for elem, value in values:
        try:
            elem.click()
        except WebDriverException:
            driver.execute_script(
                "arguments[0].focus(); arguments[0].click();", elem
            )
        time.sleep(0.1)
        elem.send_keys(Keys.CONTROL, "a")
        elem.send_keys(value)
        time.sleep(0.15)

    logging.info("Дата установлена: %s", target.strftime("%d.%m.%Y %H:%M"))


def submit_schedule(driver: webdriver.Chrome):
    """Кликает «Запланировать» и ждёт закрытия модалки."""
    btn = WebDriverWait(driver, _UPLOAD_TIMEOUT).until(
        EC.element_to_be_clickable(SEL_SUBMIT_BUTTON)
    )
    safe_click(driver, btn)
    logging.info("Кнопка «Запланировать» нажата, ждём закрытия окна")

    try:
        WebDriverWait(driver, _UPLOAD_TIMEOUT).until(
            EC.invisibility_of_element_located(SEL_EDITOR_DIALOG)
        )
    except TimeoutException:
        logging.warning(
            "Модальное окно не закрылось за %d с — продолжаем проверку.",
            _UPLOAD_TIMEOUT,
        )


def verify_upload(driver: webdriver.Chrome, title: str, timeout: int | None = None) -> bool:
    """Ищет карточку с названием в обоих разделах с поллингом."""
    if timeout is None:
        timeout = _UPLOAD_TIMEOUT
    title_norm = title.strip()
    deadline = time.time() + timeout
    attempt = 0

    while time.time() < deadline:
        attempt += 1
        for kind in ("video", "shorts"):
            for filter_text in ("Все", "Запланированные"):
                try:
                    open_tab(driver, kind)
                    if not click_filter_by_text(driver, filter_text, timeout=5):
                        continue

                    try:
                        WebDriverWait(driver, 5).until(
                            EC.presence_of_element_located(SEL_CARD_TITLE_LINK)
                        )
                    except TimeoutException:
                        continue

                    cards = driver.find_elements(*SEL_CARD_TITLE_LINK)[:VISIBLE_CARDS_LIMIT]
                    for idx, card in enumerate(cards, 1):
                        try:
                            text = (card.text or "").strip()
                        except Exception:
                            continue
                        if text == title_norm:
                            logging.info(
                                "Карточка %r найдена: раздел=%s, фильтр=%r, позиция=%d",
                                title_norm, kind, filter_text, idx,
                            )
                            return True
                except (TimeoutException, WebDriverException) as exc:
                    logging.debug("Проверка %s/%s: %s", kind, filter_text, exc)
                    continue

        if attempt == 1:
            logging.info(
                "Карточка %r пока не найдена, продолжаем поллинг (до %d с)...",
                title_norm, timeout,
            )
        time.sleep(VERIFY_POLL_INTERVAL)

    logging.error(
        "Карточка %r не найдена за %d с ни в одном разделе (Видео/Shorts) "
        "и фильтре (Все/Запланированные).",
        title_norm, timeout,
    )
    return False


def move_file(src: Path, dst_dir: Path) -> Path:
    """Переносит файл в папку dst_dir, возвращает финальный путь."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    if dst.exists():
        stem = src.stem
        suffix = src.suffix
        i = 1
        while True:
            candidate = dst_dir / f"{stem}__{i}{suffix}"
            if not candidate.exists():
                dst = candidate
                break
            i += 1
    shutil.move(str(src), str(dst))
    return dst


def move_video_and_description(video_path: Path, dst_dir: Path) -> None:
    """Переносит видео и его .txt-описание (если есть) в целевую папку."""
    desc_path = find_description_file(video_path)

    dst_video = move_file(video_path, dst_dir)
    logging.info("Видео перемещено: %s", dst_video)

    if desc_path is not None:
        try:
            dst_desc = move_file(desc_path, dst_dir)
            logging.info("Описание перемещено: %s", dst_desc)
        except OSError as exc:
            logging.warning("Не удалось перенести описание %s: %s", desc_path, exc)


# ---------------------------------------------------------------------------
# Режим --login: ручной вход в RuTube Studio
# ---------------------------------------------------------------------------

def do_login(config: configparser.ConfigParser) -> int:
    """Открывает видимый браузер с профилем для ручного входа."""
    options = Options()
    options.binary_location = config.get(
        "browser", "browser_binary", fallback=DEFAULT_BROWSER_BINARY
    ).strip()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument(f"user-agent={USER_AGENT}")

    profile_raw = config.get("browser", "profile_dir", fallback="browser_profile").strip()
    profile_path = resolve_path(profile_raw)
    profile_path.mkdir(parents=True, exist_ok=True)
    options.add_argument(f"--user-data-dir={profile_path}")
    logging.info("Профиль браузера: %s", profile_path)

    service = Service(executable_path=resolve_driver_path(config))
    try:
        driver = webdriver.Chrome(service=service, options=options)
    except WebDriverException as exc:
        msg = getattr(exc, "msg", None) or str(exc) or type(exc).__name__
        logging.error("Не удалось создать WebDriver: %s", msg)
        return 1

    try:
        driver.set_page_load_timeout(DEFAULT_PAGE_LOAD_TIMEOUT)
        logging.info("Открываю Studio для ручного входа: %s", STUDIO_URL_VIDEOS)
        driver.get(STUDIO_URL_VIDEOS)
        time.sleep(3)

        print()
        print("=" * 70)
        print("В открытом окне браузера:")
        print("  1. Войдите в RuTube Studio (логин/пароль, код и т. п.).")
        print("  2. Если нужно — переключитесь на нужную студию.")
        print("  3. Вернитесь в этот терминал и нажмите Enter.")
        print("")
        print("После этого браузер закроется, сессия сохранится в профиле.")
        print("=" * 70)
        input(">>> Нажмите Enter для завершения... ")

        logging.info("Вход завершён, браузер закрывается.")
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        logging.info("Браузер закрыт.")

    return 0


# ---------------------------------------------------------------------------
# Основной сценарий
# ---------------------------------------------------------------------------

def run(config: configparser.ConfigParser, debug: bool) -> int:
    """Выполняет один цикл загрузки. Возвращает код выхода."""
    global _WAIT_TIMEOUT, _UPLOAD_TIMEOUT

    source_dir = resolve_path(config.get("upload", "source_dir").strip())
    archive_dir = resolve_path(config.get("upload", "archive_dir").strip())
    failed_dir = resolve_path(config.get("upload", "failed_dir").strip())
    studio_name = config.get("upload", "studio_name").strip()
    publish_hour = config.getint("upload", "publish_hour", fallback=DEFAULT_PUBLISH_HOUR)
    ffprobe_path = config.get("upload", "ffprobe_path", fallback="").strip() or None
    extensions_raw = config.get(
        "upload", "video_extensions",
        fallback=".mp4, .flv, .avi, .mov, .mpg, .wmv, .m4v, .mkv, .webm, .3gp",
    )
    extensions = {
        ext.strip().lower() if ext.strip().startswith(".") else "." + ext.strip().lower()
        for ext in extensions_raw.split(",")
        if ext.strip()
    }

    _WAIT_TIMEOUT = config.getint("upload", "wait_timeout", fallback=DEFAULT_WAIT_TIMEOUT)
    _UPLOAD_TIMEOUT = config.getint("upload", "upload_timeout", fallback=DEFAULT_UPLOAD_TIMEOUT)

    if _WAIT_TIMEOUT <= 0:
        logging.error("wait_timeout должен быть положительным, получено %d", _WAIT_TIMEOUT)
        return 1
    if _UPLOAD_TIMEOUT <= 0:
        logging.error("upload_timeout должен быть положительным, получено %d", _UPLOAD_TIMEOUT)
        return 1

    logging.info("Таймауты: wait_timeout=%d с, upload_timeout=%d с", _WAIT_TIMEOUT, _UPLOAD_TIMEOUT)

    if not (0 <= publish_hour <= 23):
        logging.error("publish_hour должен быть в диапазоне 0..23, получено %d", publish_hour)
        return 1

    video = find_oldest_video(source_dir, extensions)
    if video is None:
        logging.info("В папке %s нет подходящих видеофайлов — выходим (код 2).", source_dir)
        return 2

    logging.info("Выбран файл: %s", video.name)

    info = probe_video(video, ffprobe_path)
    if not info:
        logging.error("Не удалось получить параметры видео, файл остаётся на месте.")
        return 1

    kind = detect_type(info)
    logging.info(
        "Параметры: %dx%d, %.1f с → тип %s",
        info["width"], info["height"], info["duration"], kind,
    )

    title = video.stem.strip()
    if not title:
        logging.error("Имя файла не даёт названия: %s", video)
        return 1

    # Описание из .txt (если есть) — читаем заранее
    our_description = read_description(video)

    driver = build_driver(config, debug)
    try:
        logging.info("Открываю Studio /videos")
        driver.get(STUDIO_URL_VIDEOS)
        time.sleep(3)

        if not ensure_studio(driver, studio_name):
            return 1

        open_tab(driver, kind)
        click_filter_by_text(driver, "Запланированные")
        occupied = read_first_screen_dates(driver)

        free_day = find_free_day(occupied)
        publish_dt = datetime(
            free_day.year, free_day.month, free_day.day,
            publish_hour, 0, tzinfo=MOSCOW_TZ,
        )
        logging.info("Выбран слот публикации: %s МСК", publish_dt.strftime("%d.%m.%Y %H:%M"))

        click_upload(driver)
        upload_file(driver, video)
        wait_editor(driver)
        set_title(driver, title)

        # Описание (если .txt был и прочитался) — добавляем к автошаблону
        if our_description:
            apply_description(driver, our_description)
        else:
            logging.info("Описание из файла не задано — RuTube останется с автошаблоном")

        fill_schedule(driver, publish_dt)
        submit_schedule(driver)

        if not verify_upload(driver, title):
            logging.error(
                "Карточка %r не найдена ни в одном разделе/фильтре. Файл в карантин.",
                title,
            )
            move_video_and_description(video, failed_dir)
            return 1

        move_video_and_description(video, archive_dir)
        logging.info(
            "Итог: загружено одно видео — %s, тип %s, слот %s МСК.",
            video.name, kind, publish_dt.strftime("%d.%m.%Y %H:%M"),
        )
        return 0

    except WebDriverException as exc:
        msg = getattr(exc, "msg", None) or str(exc) or type(exc).__name__
        logging.error("Ошибка браузера: %s", msg)
        return 1
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        logging.info("Браузер закрыт.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Загрузка одного видео в RuTube Studio")
    parser.add_argument("--config", default="config.ini", help="Путь к config.ini")
    parser.add_argument("--debug", action="store_true", help="Открыть видимый браузер")
    parser.add_argument(
        "--login", action="store_true",
        help="Открыть браузер для ручного входа в RuTube Studio и сохранить сессию",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = SCRIPT_DIR / config_path

    log_path = SCRIPT_DIR / SCRIPT_LOG_NAME
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, mode="a", encoding="utf-8"),
        ],
    )
    logging.info("=== Запуск rutube_uploader (v1.10) ===")
    logging.info("Конфиг: %s", config_path)

    if not config_path.is_file():
        logging.error("Конфиг не найден: %s", config_path)
        return 1

    config = load_config(config_path)

    if args.login:
        return do_login(config)

    return run(config, args.debug)


if __name__ == "__main__":
    sys.exit(main())