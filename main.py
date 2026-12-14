import network, socket, time, machine, os, hashlib, binascii, neopixel, json
try:
    import ntptime
except ImportError:
    ntptime = None
try:
    import requests
except ImportError:
    import urequests as requests
import config as C

BLUE = (0, 0, 1)
GREEN = (0, 1, 0)
RED = (1, 0, 0)
YELLOW = (1, 1, 0)
EPOCH = 946684800

led = neopixel.NeoPixel(machine.Pin(C.LED_PIN), 1)
pwr = machine.Pin(C.PWR_PIN, machine.Pin.OUT, value=0)
boot = machine.Pin(C.RESET_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
wlan = network.WLAN(network.STA_IF)
rtc = machine.RTC()
wdt = None
st = {"mode": "idle", "daily": ""}


def mark(s):
    rtc.memory(s)


def last_mark():
    try:
        return rtc.memory().decode()
    except Exception:
        return "?"


def set_led(c):
    k = C.LED_LEVEL
    led[0] = (c[0] * k, c[1] * k, c[2] * k)
    led.write()


def feed():
    if wdt:
        wdt.feed()


def nap(sec):
    while sec > 0:
        feed()
        time.sleep(min(5, sec))
        sec -= 5


def load_state():
    global st
    try:
        st = json.load(open("state.json"))
    except Exception:
        pass


def save_state():
    json.dump(st, open("state.json", "w"))


def wifi():
    if wlan.isconnected():
        return True
    set_led(BLUE)
    mark("wifi_active")
    if not wlan.active():
        wlan.active(True)
    feed()
    mark("wifi_disconnect")
    try:
        wlan.disconnect()
    except Exception:
        pass
    feed()
    mark("wifi_connect")
    wlan.connect(C.WIFI_SSID, C.WIFI_PASS)
    mark("wifi_wait")
    for _ in range(20):
        if wlan.isconnected():
            return True
        feed()
        time.sleep(1)
    mark("wifi_fail")
    try:
        wlan.disconnect()
    except Exception:
        pass
    return False


def sync_time():
    if ntptime:
        try:
            ntptime.settime()
        except Exception:
            pass


def tcp_ok(host, port):
    s = socket.socket()
    s.settimeout(5)
    try:
        s.connect(socket.getaddrinfo(host, port)[0][-1])
        return True
    except Exception:
        return False
    finally:
        s.close()


def internet_ok():
    for h, p in C.LOCAL_TARGETS:
        feed()
        if tcp_ok(h, p):
            return True
    return False


def probe(url, role):
    n = binascii.hexlify(os.urandom(8)).decode()
    exp = binascii.hexlify(hashlib.sha256(
        (C.HEALTH_SECRET + n + role).encode()).digest()).decode()
    try:
        r = requests.get("%s%s?n=%s" % (url, C.HEALTH_PATH, n), timeout=10)
        ok = r.status_code == 200 and r.text.strip() == exp
        r.close()
        return ok
    except Exception:
        return False


def cloud_ok():
    return probe(C.CLOUD_URL, "cloud")


def reserve_ok():
    return probe(C.RESERVE_URL, "reserve")


def sig(name, ts):
    return binascii.hexlify(hashlib.sha256(
        (C.JOB_SECRET + name + str(ts)).encode()).digest()).decode()


def reserve_call(path, name):
    ts = int(time.time()) + EPOCH
    try:
        r = requests.post(C.RESERVE_URL + path, timeout=10,
                          json={"job": name, "ts": ts, "sig": sig(name, ts)})
        data = r.json() if r.status_code == 200 else None
        r.close()
        return data
    except Exception:
        return None


def notify(text):
    if not wlan.isconnected():
        return
    for cid in C.TG_CHAT_IDS:
        try:
            r = requests.post(
                "https://api.telegram.org/bot%s/sendMessage" % C.TG_TOKEN,
                json={"chat_id": cid, "text": text}, timeout=10)
            r.close()
        except Exception:
            pass
        feed()


def press_power():
    pwr.value(1)
    time.sleep_ms(C.PWR_PULSE_MS)
    pwr.value(0)


def power_on():
    if reserve_ok():
        return True
    if not C.ENABLE_POWER:
        return False
    press_power()
    waited = 0
    while waited < C.BOOT_WAIT_S:
        nap(10)
        waited += 10
        if reserve_ok():
            return True
    return False


def shutdown_reserve():
    if not C.ENABLE_POWER:
        return
    reserve_call("/shutdown", "shutdown")
    waited = 0
    while waited < C.SHUTDOWN_WAIT_S:
        nap(10)
        waited += 10
        if not reserve_ok():
            return True
    notify("Резервный сервер не выключился за %d с." % C.SHUTDOWN_WAIT_S)
    return False


def wait_state(job, watch_cloud):
    waited = 0
    cfails = 0
    while waited < C.JOB_TIMEOUT_S:
        nap(15)
        waited += 15
        d = reserve_call("/status", "status")
        if d and d.get("job") == job and d.get("state") in ("done", "blocked"):
            return d["state"], d.get("msg", "")
        if watch_cloud:
            cfails = cfails + 1 if not cloud_ok() else 0
            if cfails >= 3:
                return "cloud_down", ""
    return "timeout", ""


def due_job():
    t = time.localtime()
    if t[0] < 2024:
        return None
    today = "%d-%d" % (t[0], t[7])
    if t[3] >= C.JOB_HOUR_UTC and st.get("daily") != today:
        return "weekly" if t[6] == C.WEEKLY_WEEKDAY else "daily"
    return None


def start_failover():
    if not C.ENABLE_POWER:
        notify("ТЕСТ: облако недоступно. В боевом режиме включился бы "
               "резервный сервер (failover).")
        return
    st["mode"] = "failover"
    save_state()
    if not power_on():
        notify("Облако недоступно, но резервный сервер не ответил после включения.")
        return
    reserve_call("/job", "failover")
    notify("Облако недоступно. Резервный сервер включён (failover).")


def finish_failover():
    notify("Облако снова отвечает. Отправляю БД из резерва.")
    reserve_call("/job", "push")
    res, msg = wait_state("push", False)
    if res == "done":
        shutdown_reserve()
        st["mode"] = "idle"
        notify("БД отправлена в облако. Резервный сервер выключен.")
    else:
        st["mode"] = "hold"
        notify("Отправка БД: %s %s. Резервный сервер оставлен включённым. "
               "Удерживайте BOOT для снятия блокировки." % (res, msg))
    save_state()


def run_job(job):
    t = time.localtime()
    st["daily"] = "%d-%d" % (t[0], t[7])
    save_state()
    if not C.ENABLE_POWER:
        notify("ТЕСТ: в боевом режиме запустилась бы задача %s." % job)
        return
    notify("Запускаю задачу: %s." % job)
    if not power_on():
        notify("Задача %s: резервный сервер не включился." % job)
        return
    reserve_call("/job", job)
    res, msg = wait_state(job, True)
    if res == "done":
        shutdown_reserve()
        notify("Задача %s выполнена. Сервер выключен." % job)
    elif res == "cloud_down":
        notify("Во время задачи облако пропало. Перехожу в failover.")
        st["mode"] = "failover"
        save_state()
        reserve_call("/job", "failover")
    elif res == "blocked":
        st["mode"] = "hold"
        save_state()
        notify("Задача %s заблокирована: %s. Сервер оставлен включённым." % (job, msg))
    else:
        notify("Задача %s: таймаут. Сервер оставлен включённым." % job)


def release_requested():
    if boot.value() == 0:
        t = 0
        while boot.value() == 0 and t < C.RESET_HOLD_S:
            time.sleep(1)
            feed()
            t += 1
        return t >= C.RESET_HOLD_S
    return False


def boot_window():
    set_led(YELLOW)
    for _ in range(C.BOOT_WINDOW_S * 10):
        if boot.value() == 0:
            return True
        time.sleep_ms(100)
    return False


def run():
    global wdt
    if boot_window():
        set_led(YELLOW)
        return
    wdt = machine.WDT(timeout=300000)
    cause = machine.reset_cause()
    prev = last_mark()
    load_state()
    fails = oks = 0
    last_sync = 0
    set_led(BLUE)
    wifi()
    sync_time()
    notify("Старт. reset=%s, шаг до сброса: %s, режим: %s" % (cause, prev, st["mode"]))
    while True:
        feed()
        mark("wifi")
        if not wifi():
            set_led(BLUE)
            fails = oks = 0
            nap(C.CHECK_INTERVAL)
            continue
        if time.time() - last_sync > 21600 or time.localtime()[0] < 2024:
            sync_time()
            last_sync = time.time()
        mark("release")
        if release_requested():
            st["mode"] = "idle"
            save_state()
            fails = oks = 0
            notify("Блокировка снята вручную.")
        mark("cloud")
        ok = cloud_ok()
        set_led(GREEN if ok else RED)
        mode = st["mode"]
        if mode == "idle":
            if ok:
                fails = 0
                job = due_job()
                if job:
                    mark("job")
                    run_job(job)
            else:
                mark("internet")
                if internet_ok():
                    fails += 1
                    if fails == C.FAILS_TO_FAILOVER:
                        mark("failover")
                        start_failover()
                else:
                    fails = 0
        elif mode == "failover":
            oks = oks + 1 if ok else 0
            if oks >= C.RECOVER_OKS:
                mark("push")
                finish_failover()
                oks = 0
        nap(C.CHECK_INTERVAL)


run()