// LiteCode IoT template — ESP32/ESP8266 MQTT sensor (Arduino IDE)
// Publishes JSON readings to MQTT (+ Home Assistant MQTT discovery),
// with Last-Will availability and deep-sleep friendly polling.
// Libraries (Library Manager): "PubSubClient", "ArduinoJson", "DHT sensor library"
// Pick ONE sensor block below (DHT22 / BME280 / soil / none).

#include <WiFi.h>          // ESP8266: <ESP8266WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
// #include <DHT.h>        // uncomment for DHT22/DHT11

const char* WIFI_SSID  = "YOUR_WIFI";
const char* WIFI_PASS  = "YOUR_PASSWORD";
const char* MQTT_HOST  = "192.168.1.10";   // broker IP (Mosquitto on Pi/laptop)
const int   MQTT_PORT  = 1883;
const char* MQTT_USER  = "";               // set if your broker needs auth
const char* MQTT_PASS  = "";
const char* DEVICE_ID  = "esp32-sensor-1";
const int   READ_EVERY_MS = 10000;

// const int DHT_PIN = 15; DHT dht(DHT_PIN, DHT22);

WiFiClient   wifiClient;
PubSubClient mqtt(wifiClient);

void haDiscovery() {
  // One retained discovery config -> sensor appears in Home Assistant.
  char topic[96]; snprintf(topic, sizeof(topic), "homeassistant/sensor/%s_temp/config", DEVICE_ID);
  String payload = "{\"name\":\"Temp\",\"state_topic\":\"litecode/" + String(DEVICE_ID) +
                   "/state\",\"unit_of_measurement\":\"°C\",\"value_template\":\"{{value_json.temperature}}\"}";
  mqtt.publish(topic, payload.c_str(), true);
  snprintf(topic, sizeof(topic), "homeassistant/sensor/%s_hum/config", DEVICE_ID);
  payload = "{\"name\":\"Humidity\",\"state_topic\":\"litecode/" + String(DEVICE_ID) +
            "/state\",\"unit_of_measurement\":\"%\",\"value_template\":\"{{value_json.humidity}}\"}";
  mqtt.publish(topic, payload.c_str(), true);
}

void connectAll() {
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) delay(250);
  char avail[64]; snprintf(avail, sizeof(avail), "litecode/%s/availability", DEVICE_ID);
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  while (!mqtt.connected()) {
    String cid = String("litecode-") + DEVICE_ID;
    if (mqtt.connect(cid.c_str(), MQTT_USER, MQTT_PASS, avail, 0, true, "offline")) {
      mqtt.publish(avail, "online", true);          // LWT ↔ retained online
      haDiscovery();
    } else delay(1000);                              // auto-retry w/ backoff-ish pause
  }
}

void setup() {
  Serial.begin(115200);
  // dht.begin();
  connectAll();
}

void loop() {
  if (!mqtt.connected() || WiFi.status() != WL_CONNECTED) connectAll();
  mqtt.loop();

  static unsigned long last = 0;
  if (millis() - last >= READ_EVERY_MS) {
    last = millis();
    StaticJsonDocument<256> doc;
    // float t = dht.readTemperature(); float h = dht.readHumidity();
    // if (!isnan(t)) { doc["temperature"] = t; doc["humidity"] = h; }
    doc["temperature"] = 24.5;   // <-- replace with your real sensor reads
    doc["humidity"]    = 48.0;
    doc["rssi"]        = WiFi.RSSI();
    char buf[256]; size_t n = serializeJson(doc, buf);
    char topic[64]; snprintf(topic, sizeof(topic), "litecode/%s/state", DEVICE_ID);
    mqtt.publish(topic, buf, n, false);
  }
  delay(10);
}
