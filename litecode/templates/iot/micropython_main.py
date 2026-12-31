"""LiteCode IoT template — MicroPython on ESP32 (main.py).

WiFi + MQTT (umqtt.simple) JSON publishing with retry/backoff.
Copy to the board with e.g. `mpremote cp micropython_main.py :main.py`
after editing the CONFIG block. Works alongside the Arduino template.
"""
import json
import machine
import network
import time

try:
    from umqtt.simple import MQTTClient
except ImportError:  # newer firmware: micropython-umqtt
    from umqtt import MQTTClient  # type: ignore

CONFIG = {
    "wifi_ssid": "YOUR_WIFI",
    "wifi_pass": "YOUR_PASSWORD",
    "mqtt_host": "192.168.1.10",
    "mqtt_port": 1883,
    "device_id": "esp32-micropython-1",
    "interval_s": 10,
    "led_pin": 2,
}


def read_sensors():
    """Return a dict of readings — replace with your real sensor code.

    Example with a DHT22 on GPIO 15:
        import dht
        sensor = dht.DHT22(machine.Pin(15))
        sensor.measure()
        return {"temperature": sensor.temperature(), "humidity": sensor.humidity()}
    """
    # Synthetic placeholder so the pipeline runs end-to-end out of the box:
    return {"temperature": 24.5, "humidity": 48.0}


def connect_wifi():
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(CONFIG["wifi_ssid"], CONFIG["wifi_pass"])
        for _ in range(40):  # ~10 s
            if wlan.isconnected():
                break
            time.sleep_ms(250)
    if not wlan.isconnected():
        raise RuntimeError("WiFi connection failed")
    return wlan


def main():
    led = machine.Pin(CONFIG["led_pin"], machine.Pin.OUT)
    topic = ("litecode/%s/state" % CONFIG["device_id"]).encode()
    avail = ("litecode/%s/availability" % CONFIG["device_id"]).encode()
    while True:
        try:
            connect_wifi()
            client = MQTTClient(
                client_id=("litecode-" + CONFIG["device_id"]).encode(),
                server=CONFIG["mqtt_host"], port=CONFIG["mqtt_port"])
            client.set_last_will(avail, b"offline", retain=True)
            client.connect()
            client.publish(avail, b"online", retain=True)
            while True:
                payload = json.dumps(read_sensors()).encode()
                client.publish(topic, payload)
                led.value(1)
                time.sleep_ms(120)
                led.value(0)
                time.sleep(CONFIG["interval_s"])
        except Exception as exc:  # never hard-crash the node: retry forever
            print("loop error, retrying:", exc)
            time.sleep(5)


main()
