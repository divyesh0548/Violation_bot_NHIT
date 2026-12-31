import time
import math
import io
import re
import threading
import pandas as pd
import numpy as np
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException
import psycopg2
from psycopg2 import extras
from typing import Tuple
from PIL import Image

try:
    from paddleocr import PaddleOCR
except ImportError:
    PaddleOCR = None

try:
    from .env_loader import load_env_file, get_env, get_env_int, get_env_bool
except ImportError:
    from env_loader import load_env_file, get_env, get_env_int, get_env_bool

load_env_file()

URL = "https://parivahan.gov.in/"
WAIT_TIME = 30
ELEMENT_WAIT = 15
DB_HOST = get_env("LOOKUP_DB_HOST")
DB_PORT = get_env_int("LOOKUP_DB_PORT", 5432)
DB_NAME = get_env("LOOKUP_DB_NAME")
DB_USER = get_env("LOOKUP_DB_USER")
DB_PASSWORD = get_env("LOOKUP_DB_PASSWORD")

WEB_SCRAPING_ENABLED = get_env_bool("WEB_SCRAPING_ENABLED", False)
SELENIUM_PROCESSING = get_env_bool("SELENIUM_PROCESSING", True)
SELENIUM_REMOTE_URL = get_env("SELENIUM_REMOTE_URL", "http://localhost:4444/wd/hub")
MAX_SELENIUM_GRID_NODES = get_env_int("MAX_SELENIUM_GRID_NODES", 14)

def get_db_connection():
    """Create and return a PostgreSQL database connection"""
    try:
        conn = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME,
            user=DB_USER,
            password=DB_PASSWORD
        )
        print("[DB] Connection established")
        return conn
    except psycopg2.Error as e:
        print(f"[DB-ERROR] Error connecting to database: {e}")
        return None

def check_and_restore_db_connection(conn):
    """
    Check if connection is still open. If closed, reconnect.
    
    Args:
        conn: PostgreSQL connection object
        
    Returns:
        conn: Open PostgreSQL connection (new if old one was closed)
    """
    if conn is None:
        print("[DB] Connection is None, creating new connection...")
        return get_db_connection()
    
    try:
        # Try to execute a simple query to check if connection is alive
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
        print("[DB] Connection is healthy")
        return conn
    except (psycopg2.InterfaceError, psycopg2.OperationalError) as e:
        print(f"[DB-WARNING] Connection closed ({e}), reconnecting...")
        try:
            conn.close()
        except:
            pass
        
        # Try to reconnect
        new_conn = get_db_connection()
        if new_conn:
            print("[DB] Successfully reconnected to database")
            return new_conn
        else:
            print("[DB-ERROR] Could not reconnect to database")
            return None
    except Exception as e:
        print(f"[DB-ERROR] Error checking connection: {e}")
        return conn

def _build_chrome_options(minimal=False):
    options = webdriver.ChromeOptions()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    if minimal:
        return options

    options.add_argument("--disable-gpu")
    options.page_load_strategy = "normal"
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-software-rasterizer")
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-renderer-backgrounding")
    options.add_argument("--disable-features=TranslateUI")
    options.add_argument("--remote-allow-origins=*")
    options.add_argument("--disable-web-security")
    options.add_argument("--allow-running-insecure-content")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    prefs = {
        "profile.managed_default_content_settings.images": 1,
        "profile.default_content_setting_values.notifications": 2,
        "profile.default_content_settings.popups": 0,
    }
    options.add_experimental_option("prefs", prefs)
    return options


def setup_driver(use_grid=None):
    """
    Create a Chrome WebDriver.
    When SELENIUM_PROCESSING is true and SELENIUM_REMOTE_URL is set, uses Selenium Grid (Remote).
    Otherwise launches a local Chrome instance.
    """
    if use_grid is None:
        use_grid = SELENIUM_PROCESSING and bool(SELENIUM_REMOTE_URL)

    try:
        options = _build_chrome_options()

        if use_grid:
            print(f"Connecting to Selenium Grid: {SELENIUM_REMOTE_URL}")
            driver = webdriver.Remote(
                command_executor=SELENIUM_REMOTE_URL,
                options=options,
            )
        else:
            try:
                driver = webdriver.Chrome(options=options)
            except Exception as e1:
                print(f"  [WARN] First attempt failed: {e1}")
                print("  [INFO] Retrying with explicit service configuration...")
                try:
                    service = Service()
                    driver = webdriver.Chrome(service=service, options=options)
                except Exception as e2:
                    print(f"  [WARN] Second attempt failed: {e2}")
                    print("  [INFO] Retrying with minimal options...")
                    minimal_options = _build_chrome_options(minimal=True)
                    driver = webdriver.Chrome(options=minimal_options)

        try:
            driver.maximize_window()
        except Exception as e:
            print(f"  [WARNING] Could not maximize window: {e}")

        try:
            _ = driver.current_url
            mode = "Grid Remote" if use_grid else "Local"
            print(f"Browser launched successfully ({mode}) - Driver is responsive")
        except Exception as url_error:
            print(f"  [ERROR] Driver is not responsive: {url_error}")
            try:
                driver.quit()
            except Exception:
                pass
            return None

        return driver

    except WebDriverException as e:
        print(f"Browser setup failed: {e}")
        import traceback

        print(f"Full error traceback:\n{traceback.format_exc()}")
        return None
    except Exception as e:
        print(f"Unexpected error during browser setup: {e}")
        import traceback

        print(f"Full error traceback:\n{traceback.format_exc()}")
        return None


def wait_for_page_load(driver, wait, timeout=30):
    """Wait for page to completely load."""
    try:
        print("Waiting for page to load completely...")
        wait.until(lambda driver: driver.execute_script("return document.readyState") == "complete")
        print("Page loaded completely")
        return True
    except Exception as e:
        print(f"Page load timeout: {e}")
        return False

def close_mobile_popup(driver, wait):
    """Close the mobile number update popup if it appears."""
    try:
        popup_text_xpath = "//span[contains(@class, 'english') and contains(text(), 'Update Your Mobile Number')]"
        popup_text = WebDriverWait(driver, 10).until(EC.visibility_of_element_located((By.XPATH, popup_text_xpath)))
        if popup_text:
            close_button_xpath = "//button[contains(@class, 'btn-close') and contains(@class, 'position-absolute')]"
            close_button = WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.XPATH, close_button_xpath)))
            close_button.click()
            print("Mobile number popup closed")
            time.sleep(2)
            return True
    except TimeoutException:
        return False
    except Exception as e:
        print(f"Error handling mobile popup: {e}")
        return False

def select_state_chhattisgarh(driver, wait):
    """Select Chhattisgarh from the state selection interface."""
    for attempt in range(3):
        try:
            print(f"Selecting Chhattisgarh state (attempt {attempt+1})")
            state_selectors = [
                "//div[contains(text(), 'Select State Name')]",
                "//span[contains(text(), 'Select State Name')]",
                "//a[contains(text(), 'Select State Name')]",
                "//button[contains(text(), 'Select State Name')]",
                "//*[contains(text(), 'Select State Name') and contains(@class, 'select')]",
                "//*[contains(text(), 'Select State Name')]"
            ]
            state_element = None
            for selector in state_selectors:
                try:
                    state_element = WebDriverWait(driver, 5).until(
                        EC.element_to_be_clickable((By.XPATH, selector))
                    )
                    print(f"Found state selection element with: {selector}")
                    break
                except:
                    continue

            if not state_element:
                print("Could not find state selection element")
                return False

            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", state_element)
            time.sleep(1)
            print("Clicking state selection element...")
            state_element.click()
            time.sleep(2)

            chhattisgarh_selectors = [
                "//div[contains(text(), 'CHHATTISGARH')]",
                "//span[contains(text(), 'CHHATTISGARH')]",
                "//a[contains(text(), 'CHHATTISGARH')]",
                "//li[contains(text(), 'CHHATTISGARH')]",
                "//option[contains(text(), 'CHHATTISGARH')]",
                "//*[contains(text(), 'CHHATTISGARH') and contains(@class, 'option')]",
                "//*[contains(text(), 'CHHATTISGARH')]"
            ]
            chhattisgarh_element = None
            for selector in chhattisgarh_selectors:
                try:
                    chhattisgarh_element = WebDriverWait(driver, 5).until(
                        EC.element_to_be_clickable((By.XPATH, selector))
                    )
                    print(f"Found Chhattisgarh option with: {selector}")
                    break
                except:
                    continue

            if not chhattisgarh_element:
                print("Could not find Chhattisgarh option")
                return False

            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", chhattisgarh_element)
            time.sleep(1)
            print("Clicking Chhattisgarh...")
            chhattisgarh_element.click()
            time.sleep(3)

            service_heading_xpath = "//h3[@class='top-space' and contains(text(), 'Service Name')]"
            try:
                WebDriverWait(driver, 10).until(EC.visibility_of_element_located((By.XPATH, service_heading_xpath)))
                print("State selection successful - Service Name section found")
                return True
            except:
                print("Service Name section not found yet")
                print("Retrying state selection...")
                time.sleep(2)
        except Exception as e:
            print(f"Error selecting state on attempt {attempt+1}: {e}")
            time.sleep(2)

    print("Failed to select Chhattisgarh after all attempts")
    return False

def select_service(driver, wait):
    """Select service on the service selection page."""
    for attempt in range(3):
        try:
            print(f"\nSelecting service (attempt {attempt+1})")
            print("Waiting for service dropdown...")
            service_dropdown_xpath = "//span[contains(@class,'ui-selectonemenu-label') and contains(text(),'---Select Service Name---')]"
            service_dropdown = wait.until(EC.element_to_be_clickable((By.XPATH, service_dropdown_xpath)))
            driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", service_dropdown)
            time.sleep(1)
            print("Clicking service dropdown...")
            service_dropdown.click()
            time.sleep(2)

            print("Waiting for ADVANCE PAYMENT OF ODC EXEMPTION FEE option...")
            service_option_xpath = "//li[contains(@data-label, 'ADVANCE PAYMENT OF ODC EXEMPTION FEE')]"
            service_option = wait.until(EC.element_to_be_clickable((By.XPATH, service_option_xpath)))
            print("Selecting ADVANCE PAYMENT OF ODC EXEMPTION FEE...")
            service_option.click()
            time.sleep(2)

            print("Selected service: ADVANCE PAYMENT OF ODC EXEMPTION FEE")
            print("Waiting for Go button...")
            go_button_xpath = "//button[.//span[contains(text(), 'Go')]]"
            go_button = wait.until(EC.element_to_be_clickable((By.XPATH, go_button_xpath)))
            print("Clicking Go button...")
            go_button.click()

            print("Waiting for vehicle entry page...")
            time.sleep(5)

            vehicle_input_xpath = "//input[@type='text' and @maxlength='10']"
            try:
                WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.XPATH, vehicle_input_xpath)))
                print("Successfully loaded vehicle entry page")
                return True
            except:
                print("Vehicle entry page not loaded, retrying...")
                driver.execute_script("location.reload()")
                time.sleep(3)
        except Exception as e:
            print(f"Error selecting service: {e}")
            driver.execute_script("location.reload()")
            time.sleep(3)

    print("Failed to select service after multiple attempts")
    return False

def navigate_to_tax_page(driver, wait):
    """Navigate from parivahan.gov.in to the tax collection page."""
    try:
        print("Opening parivahan.gov.in...")
        driver.get(URL)

        if not wait_for_page_load(driver, wait):
            return False

        popup_closed = close_mobile_popup(driver, wait)
        if popup_closed:
            print("Mobile number popup closed")
        else:
            print("No mobile number popup found")

        print("Hovering over Online Services...")
        online_services_xpath = "//a[@id='Online' and contains(@class, 'parent-link-with-submenu')]"
        online_services = wait.until(EC.element_to_be_clickable((By.XPATH, online_services_xpath)))
        ActionChains(driver).move_to_element(online_services).pause(2).perform()
        time.sleep(3)

        print("Clicking Checkpost Tax...")
        checkpost_tax_xpath = "//a[@href='/en/node/579' and contains(@class, 'second-child-menu')]"
        checkpost_tax = wait.until(EC.element_to_be_clickable((By.XPATH, checkpost_tax_xpath)))
        checkpost_tax.click()

        print("Waiting for Checkpost Tax page to load...")
        checkpost_title_xpath = "//span[@class='field field--name-title field--type-string field--label-hidden' and contains(text(), 'Checkpost Tax')]"
        wait.until(EC.visibility_of_element_located((By.XPATH, checkpost_title_xpath)))
        print("Checkpost Tax page loaded successfully")

        if not select_state_chhattisgarh(driver, wait):
            print("Failed to select Chhattisgarh state")
            return False

        print("Waiting for Service Name section...")
        service_heading_xpath = "//h3[@class='top-space' and contains(text(), 'Service Name')]"
        wait.until(EC.visibility_of_element_located((By.XPATH, service_heading_xpath)))
        print("Service Name section is visible")

        if not select_service(driver, wait):
            print("Failed to select service")
            return False

        print("Successfully navigated to vehicle entry page")
        return True

    except Exception as e:
        print(f"Error navigating to tax page: {e}")
        return False

def safe_click(driver, wait, xpath, description="element", timeout=15):
    """Safely click element with proper waits."""
    try:
        print(f"Waiting for {description} to be clickable...")
        elem = WebDriverWait(driver, timeout).until(EC.element_to_be_clickable((By.XPATH, xpath)))
        print(f"Clicking {description}...")
        elem.click()
        time.sleep(1)
        print(f"Successfully clicked {description}")
        return True
    except TimeoutException:
        print(f"Timeout: could not find or click {description}")
        return False
    except Exception as e:
        print(f"Error clicking {description}: {e}")
        return False


_paddle_ocr = None
_paddle_ocr_lock = threading.Lock()


def _get_paddle_ocr():
    global _paddle_ocr
    if PaddleOCR is None:
        raise RuntimeError("PaddleOCR is not installed")
    if _paddle_ocr is None:
        try:
            _paddle_ocr = PaddleOCR(
                lang="en",
                device="cpu",
                enable_mkldnn=False,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        except TypeError:
            try:
                _paddle_ocr = PaddleOCR(
                    lang="en",
                    use_angle_cls=False,
                    enable_mkldnn=False,
                    show_log=False,
                )
            except TypeError:
                _paddle_ocr = PaddleOCR(lang="en", use_angle_cls=False, show_log=False)
    return _paddle_ocr


def _result_as_mapping(result):
    if isinstance(result, dict):
        return result.get("res", result)

    payload = getattr(result, "res", None)
    if payload is None:
        payload = getattr(result, "json", None)
        if callable(payload):
            payload = payload()

    if isinstance(payload, dict):
        return payload.get("res", payload)

    if hasattr(result, "rec_texts"):
        return {
            "rec_texts": getattr(result, "rec_texts", []),
            "rec_scores": getattr(result, "rec_scores", []),
        }
    return {}


def extract_captcha_text(image_array, confidence_threshold=0.5):
    if not isinstance(image_array, np.ndarray):
        image_array = np.asarray(image_array)
    if image_array.size == 0:
        return ""

    with _paddle_ocr_lock:
        ocr = _get_paddle_ocr()
        if hasattr(ocr, "predict"):
            results = ocr.predict(image_array)
        else:
            results = ocr.ocr(image_array, cls=False)

    texts = []
    for result in results or []:
        payload = _result_as_mapping(result)
        if payload:
            recognized_texts = payload.get("rec_texts", [])
            scores = payload.get("rec_scores", [])
            for index, text in enumerate(recognized_texts):
                score = scores[index] if index < len(scores) else 1.0
                if text and float(score) >= confidence_threshold:
                    texts.append(str(text).strip())
            continue

        legacy_lines = result if isinstance(result, list) else []
        for line in legacy_lines:
            if len(line) < 2 or not isinstance(line[1], (tuple, list)):
                continue
            text, score = line[1][0], line[1][1]
            if text and float(score) >= confidence_threshold:
                texts.append(str(text).strip())

    return re.sub(r"[^A-Za-z0-9]", "", " ".join(texts)).strip()


def _wait_captcha_loaded(driver, captcha_element, timeout=10):
    WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script(
            "var i=arguments[0];return i.complete && i.naturalWidth>0;",
            captcha_element,
        )
    )
    time.sleep(0.3)


def get_captcha_image(driver, captcha_element):
    _wait_captcha_loaded(driver, captcha_element)
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center'});",
        captcha_element,
    )
    png = captcha_element.screenshot_as_png
    return np.array(Image.open(io.BytesIO(png)).convert("RGB"))


def _captcha_failed(driver):
    try:
        element = driver.find_element(By.ID, "WrongCaptchaError")
        return "display: inline" in (element.get_attribute("style") or "")
    except Exception:
        return False


def _refresh_captcha(driver, refresh_locator, captcha_locator):
    if not refresh_locator:
        return
    try:
        old_src = driver.find_element(*captcha_locator).get_attribute("src")
        driver.find_element(*refresh_locator).click()
        WebDriverWait(driver, 10).until(
            lambda d: driver.find_element(*captcha_locator).get_attribute("src") != old_src
        )
        time.sleep(0.5)
    except Exception:
        pass


def solve_captcha(
    driver,
    captcha_locator,
    input_locator,
    submit=False,
    max_attempts=3,
    refresh_locator=None,
):
    for attempt in range(1, max_attempts + 1):
        print(f"[CAPTCHA] Attempt {attempt}/{max_attempts}")
        try:
            captcha_element = WebDriverWait(driver, 10).until(
                EC.presence_of_element_located(captcha_locator)
            )
            src_before = captcha_element.get_attribute("src")
            captcha_array = get_captcha_image(driver, captcha_element)
            text = extract_captcha_text(captcha_array)
            print(f"[CAPTCHA] OCR guess: {text!r}")

            if not text:
                _refresh_captcha(driver, refresh_locator, captcha_locator)
                continue

            captcha_element = driver.find_element(*captcha_locator)
            if captcha_element.get_attribute("src") != src_before:
                print("[CAPTCHA] Image changed during OCR, retrying")
                continue

            captcha_input = WebDriverWait(driver, 10).until(
                EC.element_to_be_clickable(input_locator)
            )
            captcha_input.clear()
            captcha_input.send_keys(text)
            driver.execute_script(
                """
                const element = arguments[0];
                for (const eventName of ['input', 'change', 'keyup', 'blur']) {
                    element.dispatchEvent(new Event(eventName, {bubbles: true}));
                }
                """,
                captcha_input,
            )

            if not submit:
                return True

            try:
                driver.find_element(By.CSS_SELECTOR, "input.btnSubmit").click()
            except Exception:
                pass
            time.sleep(2)
            if not _captcha_failed(driver):
                return True
            _refresh_captcha(driver, refresh_locator, captcha_locator)
        except Exception as e:
            print(f"[CAPTCHA] OCR attempt failed: {e}")
            _refresh_captcha(driver, refresh_locator, captcha_locator)

    return False


def click_get_details(driver, wait):
    """Click the exact Get Details button and wait until it is enabled."""
    def enabled_button(d):
        button = d.find_element(By.ID, "getdetails")
        disabled = button.get_attribute("disabled")
        classes = button.get_attribute("class") or ""
        if (
            button.is_displayed()
            and button.is_enabled()
            and not disabled
            and "ui-state-disabled" not in classes
        ):
            return button
        return False

    print("Waiting for Get Details button to be enabled...")
    button = WebDriverWait(driver, 15).until(enabled_button)
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center'});",
        button,
    )
    try:
        button.click()
    except Exception as click_error:
        print(
            f"[WARN] Native Get Details click failed: {click_error}; "
            "using JavaScript fallback"
        )
        driver.execute_script("arguments[0].click();", button)
    print("[OK] Get Details clicked")


def get_vehicle_weight(driver):
    """Extract vehicle weight (GVW) from txt_laden_wt element."""
    weight = "0"
    try:
        print("Getting GVW (Laden Weight)...")
        try:
            weight_element = driver.find_element(By.ID, "txt_laden_wt")
            weight = weight_element.get_attribute('value') or "0"
            print(f"GVW (Laden Weight): {weight}")
        except Exception as e:
            print(f"Could not find laden weight by ID: {e}")
            weight_selectors = [
                "//input[contains(@id, 'laden') and contains(@class, 'ui-state-filled')]",
                "//input[contains(@name, 'laden') and contains(@class, 'ui-state-filled')]",
                "//input[contains(@id, 'weight') and contains(@class, 'ui-state-filled')]",
                "//input[contains(@name, 'weight') and contains(@class, 'ui-state-filled')]"
            ]
            for selector in weight_selectors:
                try:
                    weight_element = driver.find_element(By.XPATH, selector)
                    weight = weight_element.get_attribute('value') or "0"
                    if weight != "0":
                        print(f"Found weight via fallback: {weight}")
                        break
                except:
                    continue

            if weight == "0" or not weight:
                print("Weight is 0 or empty, checking for any weight input...")
                try:
                    all_inputs = driver.find_elements(By.XPATH, "//input[contains(@class, 'ui-state-filled')]")
                    for inp in all_inputs:
                        value = inp.get_attribute('value') or ''
                        if value and value.isdigit() and int(value) > 0:
                            try:
                                parent_text = inp.find_element(By.XPATH, "./ancestor::tr[1] | ./ancestor::div[1]").text.lower()
                                if 'weight' in parent_text or 'laden' in parent_text or 'gvw' in parent_text:
                                    weight = value
                                    print(f"Found weight via text analysis: {weight}")
                                    break
                            except:
                                continue
                except Exception as e:
                    print(f"Error in final weight search: {e}")

    except Exception as e:
        print(f"Error in get_vehicle_weight: {e}")

    return weight

def restart_browser_and_continue(driver):
    """Restart browser and continue."""
    print(f"\n[RESTART] RESTARTING BROWSER...")
    try:
        driver.quit()
        print("Closed current browser session")
    except:
        print("Could not properly close browser")

    time.sleep(3)

    new_driver = setup_driver()
    if not new_driver:
        print("Could not restart browser — aborting")
        return None, None

    new_wait = WebDriverWait(new_driver, WAIT_TIME)

    print("Re-navigating to tax page...")
    if not navigate_to_tax_page(new_driver, new_wait):
        print("Could not navigate to tax page after restart — aborting")
        new_driver.quit()
        return None, None

    print("[OK] Browser restarted successfully")
    return new_driver, new_wait

def insert_vehicle_to_checkpost(cursor, veh_reg_no, weight):
    """Insert or update a single vehicle record into appropriate table based on weight.
    
    - If 0 < weight < 100: Insert/Update into capacity_vehicle_numbers table
    - If weight >= 100: Insert/Update into checkpostmaster table
    
    If vehicle exists in checkpostmaster, update its weight.
    If vehicle exists in the target table, update its weight.
    Otherwise, insert new record.
    
    Returns: (success: bool, message: str, table_name: str)
    """
    try:
        # Convert weight to float and validate
        try:
            weight_value = float(weight)
        except (TypeError, ValueError):
            return False, f"Invalid weight: {weight}", None

        # Zero and non-finite weights are invalid. Reject them before querying
        # or modifying either table so they can never be persisted.
        if not math.isfinite(weight_value) or weight_value <= 0:
            return False, f"Invalid weight: {weight}", None

        # First, check if vehicle exists in checkpostmaster (regardless of target table)
        check_checkpost_query = """
        SELECT COUNT(*) as count
        FROM checkpostmaster
        WHERE "Unique Vehicle Number" = %s
        """
        cursor.execute(check_checkpost_query, (veh_reg_no,))
        checkpost_result = cursor.fetchone()
        exists_in_checkpost = checkpost_result[0] > 0

        # Determine which table to use based on weight
        if weight_value < 100:
            table_name = "capacity_vehicle_numbers"
        else:
            table_name = "checkpostmaster"

        # If vehicle exists in checkpostmaster, always update checkpostmaster
        if exists_in_checkpost:
            update_query = """
            UPDATE checkpostmaster
            SET weight = %s
            WHERE "Unique Vehicle Number" = %s
            """
            cursor.execute(update_query, (weight_value, veh_reg_no))
            return True, f"Updated weight in checkpostmaster", "checkpostmaster"

        # Check if vehicle already exists in the target table
        check_query = f"""
        SELECT COUNT(*) as count
        FROM {table_name}
        WHERE "Unique Vehicle Number" = %s
        """
        cursor.execute(check_query, (veh_reg_no,))
        result = cursor.fetchone()

        if result[0] > 0:
            # Update existing record
            update_query = f"""
            UPDATE {table_name}
            SET weight = %s
            WHERE "Unique Vehicle Number" = %s
            """
            cursor.execute(update_query, (weight_value, veh_reg_no))
            return True, f"Updated weight in {table_name}", table_name
        else:
            # Insert new vehicle into the appropriate table
            insert_query = f"""
            INSERT INTO {table_name}
            ("Unique Vehicle Number", "weight")
            VALUES (%s, %s)
            """
            cursor.execute(insert_query, (veh_reg_no, weight_value))
            return True, f"Added successfully to {table_name}", table_name

    except psycopg2.Error as e:
        return False, f"Database error: {e}", None
    except Exception as e:
        return False, f"Error: {e}", None

def process_single_vehicle(driver, wait, vehicle_no, idx, df):
    """Process a single vehicle - extract weight only."""
    max_retries = 5
    retry_count = 0

    while retry_count <= max_retries:
        try:
            print(f"\n{'='*50}")
            print(f"Processing {idx+1}/{len(df)} — Vehicle: {vehicle_no} (Attempt {retry_count + 1})")
            print(f"{'='*50}")

            print("Quick refreshing page...")
            driver.execute_script("location.reload()")
            time.sleep(2)

            vehicle_input_xpath = "//input[@type='text' and @maxlength='10']"

            print("Waiting for Vehicle Number input to be interactable...")
            try:
                input_element = WebDriverWait(driver, 15).until(EC.element_to_be_clickable((By.XPATH, vehicle_input_xpath)))
                print("[OK] Vehicle Number input found and ready")
            except TimeoutException:
                print("[ERROR] Timeout: could not find Vehicle Number input")
                if retry_count < max_retries:
                    retry_count += 1
                    print(f"[RETRY] Attempting browser restart ({retry_count}/{max_retries})...")
                    new_driver, new_wait = restart_browser_and_continue(driver)
                    if new_driver:
                        driver = new_driver
                        wait = new_wait
                        continue
                    else:
                        break
                else:
                    print("[ERROR] Max retries reached")
                    df.at[idx, "Weight"] = "Error - Input Not Found"
                    return driver, wait, False

            try:
                popup_xpath = "//div[contains(@class,'ui-dialog') and contains(@style,'display: block')]"
                popup = WebDriverWait(driver, 2).until(EC.visibility_of_element_located((By.XPATH, popup_xpath)))
                if popup:
                    ok_button_xpath = "//div[contains(@class,'ui-dialog')]//button[.//span[contains(text(),'OK') or contains(text(),'Ok')]]"
                    safe_click(driver, wait, ok_button_xpath, "OK button on popup")
            except TimeoutException:
                pass

            try:
                input_element = WebDriverWait(driver, 5).until(EC.element_to_be_clickable((By.XPATH, vehicle_input_xpath)))
                driver.execute_script("arguments[0].value = arguments[1];", input_element, vehicle_no)
                print("[OK] Vehicle number entered via JavaScript")
            except:
                input_element.clear()
                input_element.send_keys(vehicle_no)
                print("[OK] Vehicle number entered")

            try:
                captcha_locator = (By.CSS_SELECTOR, "img[src*='DispplayCaptcha']")
                WebDriverWait(driver, 3).until(
                    EC.presence_of_element_located(captcha_locator)
                )
                captcha_solved = solve_captcha(
                    driver,
                    captcha_locator=captcha_locator,
                    input_locator=(
                        By.XPATH,
                        "//img[contains(@src,'DispplayCaptcha')]/following::input[1]",
                    ),
                    submit=False,
                    max_attempts=3,
                    refresh_locator=(By.ID, "captcha_image_btn"),
                )
                if not captcha_solved:
                    raise RuntimeError("Could not solve CAPTCHA")
            except TimeoutException:
                print("[INFO] CAPTCHA not present; continuing")

            click_get_details(driver, wait)

            print("Waiting for vehicle details...")
            time.sleep(3)

            popup_appeared = False
            data_appeared = False

            for attempt in range(3):
                try:
                    popup_xpath = "//div[contains(@class,'ui-dialog') and contains(@style,'display: block')]"
                    try:
                        popup = WebDriverWait(driver, 2).until(EC.visibility_of_element_located((By.XPATH, popup_xpath)))
                        popup_appeared = True
                        print("Popup detected - no data available")
                        break
                    except TimeoutException:
                        pass

                    try:
                        filled_fields = driver.find_elements(By.XPATH, "//input[@class='ui-state-filled'] | //span[contains(@class,'ui-selectonemenu-label') and not(contains(text(),'---Select'))]")
                        if filled_fields:
                            data_appeared = True
                            print("[OK] Vehicle details loaded")
                            break
                    except:
                        pass

                except Exception:
                    pass

                if not popup_appeared and not data_appeared:
                    time.sleep(1)

            if popup_appeared:
                ok_button_xpath = "//div[contains(@class,'ui-dialog')]//button[.//span[contains(text(),'OK') or contains(text(),'Ok')]]"
                safe_click(driver, wait, ok_button_xpath, "OK button on popup")
                df.at[idx, "Weight"] = "N/A"
                print("[OK] Marked as N/A (no data available)")
                return driver, wait, True

            elif data_appeared:
                weight = get_vehicle_weight(driver)
                df.at[idx, "Weight"] = weight
                print(f"[OK] Weight extracted: {weight}")
                return driver, wait, True

            else:
                # No data loaded after 2 attempts - restart browser and retry
                print("[WARNING] No data loaded after attempts - restarting browser...")
                new_driver, new_wait = restart_browser_and_continue(driver)
                if new_driver:
                    # Browser restarted successfully - retry this vehicle
                    print(f"[RETRY] Re-processing vehicle {vehicle_no} after browser restart...")
                    driver = new_driver
                    wait = new_wait
                    return process_single_vehicle(driver, wait, vehicle_no, idx, df)
                else:
                    # Browser restart failed - mark as error
                    print(f"[ERROR] Could not restart browser for {vehicle_no}")
                    df.at[idx, "Weight"] = "Error - Browser Restart Failed"
                    return driver, wait, False

        except Exception as e:
            print(f"Error processing {vehicle_no}: {e}")
            if retry_count < max_retries:
                retry_count += 1
                print(f"[RETRY] Attempting browser restart ({retry_count}/{max_retries})...")
                new_driver, new_wait = restart_browser_and_continue(driver)
                if new_driver:
                    driver = new_driver
                    wait = new_wait
                    continue
                else:
                    break
            else:
                print("[ERROR] Max retries reached")
                df.at[idx, "Weight"] = "Error"
                return driver, wait, False

    df.at[idx, "Weight"] = "Error - Max Retries"
    return driver, wait, False

def check_vehicle_in_database(cursor, vehicle_no, table_name):
    """Check if vehicle exists in database table and return weight if found."""
    try:
        query = f"""
        SELECT weight
        FROM {table_name}
        WHERE "Unique Vehicle Number" = %s
        """
        cursor.execute(query, (vehicle_no,))
        result = cursor.fetchone()
        if result:
            return result[0]  # Return weight
        return None
    except psycopg2.Error as e:
        print(f"[DB-ERROR] Error checking {table_name} for {vehicle_no}: {e}")
        return None

INVALID_WEIGHTS = [
    "N/A",
    "Error",
    "Error - Input Not Found",
    "Error - Browser Restart Failed",
    "Error - Max Retries",
]


def _navigate_with_retries(driver, wait, max_nav_attempts=5):
    """Navigate to tax page; restart browser on failure. Returns (driver, wait, success)."""
    for nav_attempt in range(1, max_nav_attempts + 1):
        print(f"[Attempt {nav_attempt}/{max_nav_attempts}] Navigating to tax page...")
        if navigate_to_tax_page(driver, wait):
            print("[OK] Navigation successful")
            return driver, wait, True

        if nav_attempt < max_nav_attempts:
            print("Restarting browser and retrying...")
            try:
                driver.quit()
            except Exception:
                pass
            time.sleep(5)
            driver = setup_driver()
            if not driver:
                return None, None, False
            wait = WebDriverWait(driver, WAIT_TIME)

    return driver, wait, False


def _scrape_chunk_worker(chunk_df, veh_col, worker_id):
    """
    Scrape one chunk of vehicles on a dedicated Grid/local browser session.
    Returns list of result dicts: {idx, vehicle_no, weight, db_message, table_name, updated}.
    """
    results = []
    prefix = f"[W{worker_id}]"
    print(f"{prefix} Starting — {len(chunk_df)} vehicles")

    driver = setup_driver()
    if not driver:
        print(f"{prefix} Could not start browser — marking chunk as error")
        for idx, row in chunk_df.iterrows():
            results.append(
                {
                    "idx": idx,
                    "vehicle_no": str(row[veh_col]).strip(),
                    "weight": "Error - Browser Restart Failed",
                    "db_ok": False,
                    "db_message": None,
                    "table_name": None,
                    "updated": False,
                }
            )
        return results

    wait = WebDriverWait(driver, WAIT_TIME)
    driver, wait, nav_ok = _navigate_with_retries(driver, wait)
    if not nav_ok:
        print(f"{prefix} Navigation failed — skipping chunk")
        try:
            if driver:
                driver.quit()
        except Exception:
            pass
        for idx, row in chunk_df.iterrows():
            results.append(
                {
                    "idx": idx,
                    "vehicle_no": str(row[veh_col]).strip(),
                    "weight": "Error - Browser Restart Failed",
                    "db_ok": False,
                    "db_message": None,
                    "table_name": None,
                    "updated": False,
                }
            )
        return results

    conn = get_db_connection()
    local_df = chunk_df.copy()

    try:
        for remaining_idx, row in local_df.iterrows():
            vehicle_no = str(row[veh_col]).strip()
            if not vehicle_no or vehicle_no == "nan":
                continue

            driver, wait, success = process_single_vehicle(
                driver, wait, vehicle_no, remaining_idx, local_df
            )
            weight = local_df.at[remaining_idx, "Weight"] if success else "Error"
            result = {
                "idx": remaining_idx,
                "vehicle_no": vehicle_no,
                "weight": weight,
                "db_ok": False,
                "db_message": None,
                "table_name": None,
                "updated": False,
            }

            if (
                success
                and weight
                and weight not in INVALID_WEIGHTS
                and conn is not None
            ):
                try:
                    conn = check_and_restore_db_connection(conn)
                    if conn is not None:
                        cursor = conn.cursor()
                        ok, message, table_name = insert_vehicle_to_checkpost(
                            cursor, vehicle_no, weight
                        )
                        conn.commit()
                        result["db_ok"] = ok
                        result["db_message"] = message
                        result["table_name"] = table_name
                        result["updated"] = bool(message and "Updated" in message)
                        print(f"{prefix} [DB] {vehicle_no}: {message}")
                except Exception as e:
                    print(f"{prefix} [DB-ERROR] {vehicle_no}: {e}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass

            results.append(result)
            print(f"{prefix} Progress: {vehicle_no} -> {weight}")
            time.sleep(1)
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    print(f"{prefix} Finished — {len(results)} results")
    return results


def scrape_vehicle_weights(df_input):
    """
    Look up vehicle weights from checkpostmaster, then web-scrape remaining vehicles.

    When SELENIUM_PROCESSING=true: scrape in parallel via Selenium Grid (Remote WebDriver).
    When SELENIUM_PROCESSING=false: scrape sequentially with a local Chrome browser (no Grid).

    Returns DataFrame with Weight column populated.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    print("=" * 80)
    print("STARTING VEHICLE WEIGHT LOOKUP AND SCRAPING (CHHATTISGARH)")
    if not WEB_SCRAPING_ENABLED:
        print("Mode: Web scraping disabled (using checkpostmaster data only)")
    elif SELENIUM_PROCESSING:
        print(f"Mode: Selenium Grid (parallel, max nodes={MAX_SELENIUM_GRID_NODES})")
    else:
        print("Mode: Local Chrome (sequential, no Grid)")
    print("=" * 80)

    df = df_input.copy()

    veh_col = None
    for col in df.columns:
        if "veh" in col.lower() and "reg" in col.lower():
            veh_col = col
            break

    if veh_col is None:
        print("[ERROR] Could not find vehicle number column in dataframe")
        return df

    df["Weight"] = ""
    print(f"Total vehicles to process: {len(df)}")

    if len(df) == 0:
        print("No vehicles to process.")
        return df

    conn = get_db_connection()
    if not conn:
        print("[ERROR] Could not connect to database")
        return df

    cursor = conn.cursor()

    print("\n" + "=" * 80)
    print("STEP 1: Checking checkpostmaster table...")
    print("=" * 80)

    checkpostmaster_found = 0
    not_found_count = 0
    zero_or_null_count = 0

    for idx, row in df.iterrows():
        vehicle_no = str(row[veh_col]).strip()
        if not vehicle_no or vehicle_no == "nan":
            continue

        weight = check_vehicle_in_database(cursor, vehicle_no, "checkpostmaster")
        if weight is not None:
            try:
                weight_float = float(weight)
                if weight_float > 0:
                    df.at[idx, "Weight"] = str(weight)
                    checkpostmaster_found += 1
                    print(f"  [FOUND] {vehicle_no}: Weight = {weight} (from checkpostmaster)")
                else:
                    zero_or_null_count += 1
                    print(
                        f"  [FOUND BUT ZERO/NULL] {vehicle_no}: Weight = {weight} (will be web scraped)"
                    )
            except (ValueError, TypeError):
                zero_or_null_count += 1
                print(f"  [FOUND BUT NULL] {vehicle_no}: Weight is null (will be web scraped)")
        else:
            not_found_count += 1
            print(f"  [NOT FOUND] {vehicle_no}: Not in checkpostmaster (will be web scraped)")

    print("\nSummary:")
    print(f"  Found with valid weight: {checkpostmaster_found}")
    print(f"  Found but zero/null: {zero_or_null_count}")
    print(f"  Not found: {not_found_count}")
    print(f"  Total to scrape: {zero_or_null_count + not_found_count}")

    try:
        conn.close()
    except Exception:
        pass

    if not WEB_SCRAPING_ENABLED:
        print("\n[OK] Web scraping disabled by WEB_SCRAPING_ENABLED=false")
        print("[OK] Continuing with valid vehicle weights found in checkpostmaster")
        return df

    def is_empty_weight(weight):
        if pd.isna(weight):
            return True
        weight_str = str(weight).strip()
        return weight_str == "" or weight_str.lower() in ("nan", "none")

    remaining_mask = df["Weight"].apply(is_empty_weight)
    remaining_df = df[remaining_mask].copy()
    remaining_count = len(remaining_df)

    if remaining_count > 0:
        valid_vehicle_mask = remaining_df[veh_col].apply(
            lambda x: str(x).strip() not in ["", "nan", "None"]
        )
        remaining_df = remaining_df[valid_vehicle_mask].copy()
        remaining_count = len(remaining_df)

    scraped_count = 0
    db_added_count = 0
    db_updated_count = 0
    checkpostmaster_added = 0
    checkpostmaster_updated = 0
    capacity_added = 0

    print("\n" + "=" * 80)
    print(f"STEP 2: Web scraping {remaining_count} remaining vehicles...")
    print("=" * 80)

    def merge_results(all_results):
        nonlocal scraped_count, db_added_count, db_updated_count
        nonlocal checkpostmaster_added, checkpostmaster_updated, capacity_added
        for result in all_results:
            df.at[result["idx"], "Weight"] = result["weight"]
            scraped_count += 1
            if not result["db_ok"]:
                continue
            if result["updated"]:
                db_updated_count += 1
                if result["table_name"] == "checkpostmaster":
                    checkpostmaster_updated += 1
            else:
                db_added_count += 1
                if result["table_name"] == "checkpostmaster":
                    checkpostmaster_added += 1
                elif result["table_name"] == "capacity_vehicle_numbers":
                    capacity_added += 1

    if remaining_count == 0:
        print("[OK] No vehicles need web scraping")
    elif not SELENIUM_PROCESSING:
        # Normal local Chrome scraping (single browser, sequential)
        print("[LOCAL] SELENIUM_PROCESSING=false — using local Chrome (no Grid)")
        start_time = time.perf_counter()
        all_results = _scrape_chunk_worker(remaining_df, veh_col, worker_id=1)
        merge_results(all_results)
        elapsed = time.perf_counter() - start_time
        hrs = int(elapsed // 3600)
        mins = int((elapsed % 3600) // 60)
        secs = int(elapsed % 60)
        print(f"\nWeb scraping completed in {hrs:02d}:{mins:02d}:{secs:02d}")
    else:
        # Parallel Selenium Grid scraping
        try:
            from selenium_grid_manager import split_dataframe
        except ImportError:
            import sys
            from pathlib import Path

            repo_root = Path(__file__).resolve().parent.parent
            if str(repo_root) not in sys.path:
                sys.path.insert(0, str(repo_root))
            from selenium_grid_manager import split_dataframe

        worker_count = max(1, min(MAX_SELENIUM_GRID_NODES, remaining_count))
        chunks = split_dataframe(remaining_df, worker_count)
        print(
            f"[GRID] Scraping {remaining_count} vehicles with {len(chunks)} parallel worker(s) "
            f"(max nodes={MAX_SELENIUM_GRID_NODES})"
        )

        start_time = time.perf_counter()
        all_results = []

        with ThreadPoolExecutor(max_workers=len(chunks)) as executor:
            futures = {
                executor.submit(_scrape_chunk_worker, chunk, veh_col, i + 1): i
                for i, chunk in enumerate(chunks)
            }
            for future in as_completed(futures):
                worker_idx = futures[future]
                try:
                    chunk_results = future.result()
                    all_results.extend(chunk_results)
                except Exception as e:
                    print(f"[ERROR] Worker {worker_idx + 1} failed: {e}")

        merge_results(all_results)

        elapsed = time.perf_counter() - start_time
        hrs = int(elapsed // 3600)
        mins = int((elapsed % 3600) // 60)
        secs = int(elapsed % 60)
        print(f"\nWeb scraping completed in {hrs:02d}:{mins:02d}:{secs:02d}")

    print("\n" + "=" * 80)
    print("PROCESSING COMPLETE")
    print("=" * 80)
    print(f"Total vehicles processed: {len(df)}")
    print(f"Found in checkpostmaster: {checkpostmaster_found}")
    print(f"Web scraped: {scraped_count}")
    print(f"Added to checkpostmaster: {checkpostmaster_added}")
    print(f"Updated in checkpostmaster: {checkpostmaster_updated}")
    print(f"Added to capacity_vehicle_numbers: {capacity_added}")
    print("=" * 80)

    df.to_excel("vehicle_check_results_with_weights.xlsx", sheet_name="Not Found", index=False)

    return df


# Backward-compatible alias
scrape_vehicle_weights_chhattisgarh = scrape_vehicle_weights

# Example usage when running standalone
if __name__ == "__main__":
    # Load from Excel
    EXCEL_PATH = "test.xlsx"
    # SHEET_NAME = "Not Found"
    SHEET_NAME = "Sheet1"

    df_not_found = pd.read_excel(EXCEL_PATH, sheet_name=SHEET_NAME, dtype=str)

    print(f"Loaded {len(df_not_found)} vehicles from Excel")

    # Scrape weights and update database immediately
    df_updated = scrape_vehicle_weights(df_not_found)

    # Save back to Excel
    with pd.ExcelFile(EXCEL_PATH) as xls:
        sheets_dict = {sheet: pd.read_excel(xls, sheet_name=sheet) for sheet in xls.sheet_names}

    sheets_dict[SHEET_NAME] = df_updated

    with pd.ExcelWriter(EXCEL_PATH, engine='openpyxl') as writer:
        for sheet, data in sheets_dict.items():
            data.to_excel(writer, sheet_name=sheet, index=False)

    print(f"[OK] Results saved back to '{EXCEL_PATH}'")

