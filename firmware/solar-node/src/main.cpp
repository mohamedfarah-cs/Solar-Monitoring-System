/**
 * @file main.cpp
 * @brief BardBox solar panel Wi-Fi node.
 *
 * Measures up to four solar panels through voltage dividers and reports the
 * voltages over USB serial, HTTP, JSON and the BardBox TCP protocol.
 *
 * Board: Adafruit Feather ESP32-S3 No PSRAM
 * ADC: Adafruit ADS1015 over I2C/STEMMA QT at address 0x48, inputs A0-A3
 *
 * @author Mohamed Farah
 */

#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <WebServer.h>
#include <Adafruit_ADS1X15.h>
#include <math.h>
#include "secrets.h"

constexpr char FW_VERSION[] = "1.1";
constexpr char PROTOCOL_VERSION[] = "bardbox-node-v1";
constexpr char NODE_TYPE[] = "solar_panel";
constexpr char NODE_MODEL[] = "ads1015_four_panel_wifi";

// Per-node values come from secrets.h.
// WIFI_HAS_PASSWORD = 1 for secured Wi-Fi and 0 for open Wi-Fi.
#ifndef WIFI_HAS_PASSWORD
#define WIFI_HAS_PASSWORD 1
#endif

#ifndef NODE_NAME
#define NODE_NAME "BardBox Solar Panel Node"
#endif

constexpr unsigned long SAMPLE_INTERVAL_MS = 1000;  ///< Time between streamed samples
constexpr unsigned long WIFI_RETRY_MS = 10000;  ///< Wait between Wi-Fi attempts

constexpr uint8_t ADS_I2C_ADDRESS = 0x48;
constexpr size_t PANEL_CHANNEL_COUNT = 4;
constexpr size_t ADC_SAMPLES_PER_READING = 16;  ///< Samples averaged per reading
constexpr float ADS_VDD_V = 3.3f;
constexpr float ADS_FULL_SCALE_V = 2.048f;  ///< ADC range at GAIN_TWO
constexpr float ADS_CLIP_WARNING_V = 2.00f;  ///< Inputs at or above this count as saturated
constexpr float ADS_LSB_V = 0.001f;

constexpr uint8_t ADS_CHANNELS[PANEL_CHANNEL_COUNT] = {0, 1, 2, 3};
/** @brief Divider resistor between each panel and its ADC input. */
constexpr float PANEL_R1_OHMS[PANEL_CHANNEL_COUNT] = {
  100000.0f, 100000.0f, 100000.0f, 100000.0f
};
/** @brief Divider resistor between each ADC input and ground. */
constexpr float PANEL_R2_OHMS[PANEL_CHANNEL_COUNT] = {
  10000.0f, 10000.0f, 10000.0f, 10000.0f
};

Adafruit_ADS1015 ads;
bool adsConnected = false;

WiFiServer tcpServer(TCP_SERVER_PORT_VALUE);
WebServer webServer(HTTP_SERVER_PORT_VALUE);
WiFiClient tcpClient;

bool tcpStreaming = false;
unsigned long lastTcpSampleMs = 0;
unsigned long lastSerialSampleMs = 0;
unsigned long lastWifiAttemptMs = 0;

/** @brief Result of measuring one panel. */
struct PanelReading {
  int16_t raw;  ///< Average ADC value in counts
  float adc_voltage_v;  ///< Voltage at the ADC input
  float panel_voltage_v;  ///< Calculated panel voltage
  bool valid;  ///< True if the voltage can be used
  bool saturated;  ///< True if the input was too high
};

PanelReading panelReadings[PANEL_CHANNEL_COUNT];

/**
 * @brief Calculates a channel's voltage-divider ratio, R2 / (R1 + R2).
 *
 * @param channel Panel channel, 0 to 3.
 * @return Divider ratio, or NAN if the channel or resistors are invalid.
 */
float dividerRatio(size_t channel) {
  if (channel >= PANEL_CHANNEL_COUNT) return NAN;
  const float r1 = PANEL_R1_OHMS[channel];
  const float r2 = PANEL_R2_OHMS[channel];
  if (r1 < 0.0f || r2 <= 0.0f) return NAN;
  return r2 / (r1 + r2);
}

/**
 * @brief Converts an ADC value to volts at the current gain.
 *
 * @param raw ADC value in counts.
 * @return Voltage at the ADC input, in volts.
 */
float adcCountsToVolts(int16_t raw) {
  return ads.computeVolts(raw);
}

/**
 * @brief Converts the divided ADC voltage back to the panel voltage.
 *
 * @param adcVoltage Voltage at the ADC input, in volts.
 * @param channel Panel channel, 0 to 3.
 * @return Panel voltage in volts, or NAN if the divider is invalid.
 */
float adcVoltageToPanelVoltage(float adcVoltage, size_t channel) {
  const float ratio = dividerRatio(channel);
  if (!isfinite(ratio) || ratio <= 0.0f) return NAN;
  return adcVoltage / ratio;
}

/**
 * @brief Measures one panel by averaging several ADC samples.
 *
 * @param channel Panel channel, 0 to 3.
 * @return Reading; its valid flag is false if the ADC is missing, the input is
 *         saturated or no sample was usable.
 */
PanelReading readPanelChannel(size_t channel) {
  PanelReading result{};
  result.adc_voltage_v = NAN;
  result.panel_voltage_v = NAN;

  if (!adsConnected || channel >= PANEL_CHANNEL_COUNT) return result;

  // Discard first conversion after switching ADS1015 multiplexer channels.
  (void)ads.readADC_SingleEnded(ADS_CHANNELS[channel]);

  int32_t rawSum = 0;
  float voltageSum = 0.0f;
  size_t validSampleCount = 0;
  bool anySaturatedSample = false;

  for (size_t sample = 0; sample < ADC_SAMPLES_PER_READING; ++sample) {
    const int16_t raw = ads.readADC_SingleEnded(ADS_CHANNELS[channel]);
    const float adcVoltage = adcCountsToVolts(raw);

    if (raw < 0 || !isfinite(adcVoltage) || adcVoltage < 0.0f) continue;
    if (adcVoltage >= ADS_CLIP_WARNING_V) anySaturatedSample = true;

    rawSum += raw;
    voltageSum += adcVoltage;
    ++validSampleCount;
  }

  result.saturated = anySaturatedSample;
  if (validSampleCount == 0) return result;

  result.raw = static_cast<int16_t>(
    lroundf(static_cast<float>(rawSum) / validSampleCount)
  );
  result.adc_voltage_v = voltageSum / validSampleCount;

  if (result.saturated ||
      result.adc_voltage_v >= ADS_CLIP_WARNING_V ||
      result.adc_voltage_v > ADS_FULL_SCALE_V) {
    return result;
  }

  result.panel_voltage_v = adcVoltageToPanelVoltage(result.adc_voltage_v, channel);
  result.valid = isfinite(result.panel_voltage_v) && result.panel_voltage_v >= 0.0f;
  if (!result.valid) result.panel_voltage_v = NAN;
  return result;
}

/** @brief Measures all panels and stores the results in panelReadings. */
void updatePanelReadings() {
  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    panelReadings[channel] = readPanelChannel(channel);
  }
}

/**
 * @brief Sends a panel voltage as a CSV value, or nothing if it is invalid.
 *
 * @param client TCP client that receives the value.
 * @param reading Panel reading to send.
 */
void printCsvVoltage(WiFiClient& client, const PanelReading& reading) {
  if (!reading.valid) return;
  client.print(reading.panel_voltage_v, 4);
}

/**
 * @brief Adds a voltage to a JSON string, or null if it is invalid.
 *
 * @param body JSON text to extend.
 * @param reading Panel reading to add.
 * @param panelVoltage True for the panel voltage, false for the ADC voltage.
 */
void appendJsonNumberOrNull(String& body, const PanelReading& reading, bool panelVoltage) {
  if (!reading.valid) {
    body += "null";
    return;
  }
  body += panelVoltage ? String(reading.panel_voltage_v, 4)
                       : String(reading.adc_voltage_v, 4);
}

/** @brief Measures all panels and prints them to the Serial Monitor. */
void printSerialReading() {
  updatePanelReadings();
  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    const PanelReading& reading = panelReadings[channel];
    Serial.print("A");
    Serial.print(channel);
    Serial.print(": ");
    if (!reading.valid) {
      Serial.print(reading.saturated ? "SATURATED" : "INVALID");
    } else {
      Serial.print("raw=");
      Serial.print(reading.raw);
      Serial.print(" adc_v=");
      Serial.print(reading.adc_voltage_v, 4);
      Serial.print(" panel_v=");
      Serial.print(reading.panel_voltage_v, 4);
    }
    if (channel + 1 < PANEL_CHANNEL_COUNT) Serial.print(" | ");
  }
  Serial.println();
}

/** @brief Prints the node's identity, ADC and Wi-Fi details to the Serial Monitor. */
void printSerialInfo() {
  Serial.print("BARD_BOX_NODE,uid=");
  Serial.print(NODE_UID);
  Serial.print(",node_type=");
  Serial.print(NODE_TYPE);
  Serial.print(",node_name=");
  Serial.print(NODE_NAME);
  Serial.print(",node_model=");
  Serial.print(NODE_MODEL);
  Serial.print(",fw_version=");
  Serial.print(FW_VERSION);
  Serial.print(",protocol_version=");
  Serial.print(PROTOCOL_VERSION);
  Serial.print(",adc=");
  Serial.print(adsConnected ? 1 : 0);
  Serial.print(",adc_address=0x");
  Serial.print(ADS_I2C_ADDRESS, HEX);
  Serial.print(",channels=A0-A3,gain=GAIN_TWO,wifi=");
  Serial.print(WiFi.status() == WL_CONNECTED ? 1 : 0);
  Serial.print(",ip=");
  Serial.print(WiFi.localIP());
  Serial.print(",rssi_dbm=");
  Serial.println(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
}

/** @brief Answers web requests for / with a plain-text status page. */
void handleHttpRoot() {
  updatePanelReadings();
  String body;
  body.reserve(1200);
  body += "uid=" + String(NODE_UID) + "\n";
  body += "node_type=" + String(NODE_TYPE) + "\n";
  body += "node_name=" + String(NODE_NAME) + "\n";
  body += "node_model=" + String(NODE_MODEL) + "\n";
  body += "fw_version=" + String(FW_VERSION) + "\n";
  body += "protocol_version=" + String(PROTOCOL_VERSION) + "\n";
  body += "adc_connected=" + String(adsConnected ? 1 : 0) + "\n";
  body += "adc_address=0x" + String(ADS_I2C_ADDRESS, HEX) + "\n";
  body += "adc_channels=A0-A3\n";
  body += "ads_gain=GAIN_TWO\n";
  body += "ads_supply_v=" + String(ADS_VDD_V, 3) + "\n";
  body += "ads_full_scale_v=" + String(ADS_FULL_SCALE_V, 3) + "\n";

  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    const PanelReading& r = panelReadings[channel];
    body += "panel_voltage_a" + String(channel) + "_v=";
    body += r.valid ? String(r.panel_voltage_v, 4) : "nan";
    body += "\nvoltage_ok_a" + String(channel) + "=" + String(r.valid ? 1 : 0);
    body += "\nsaturated_a" + String(channel) + "=" + String(r.saturated ? 1 : 0) + "\n";
  }

  body += "panel_voltage_v=";
  body += panelReadings[0].valid ? String(panelReadings[0].panel_voltage_v, 4) : "nan";
  body += "\nwifi=" + String(WiFi.status() == WL_CONNECTED ? 1 : 0);
  body += "\nip=" + WiFi.localIP().toString();
  body += "\nrssi_dbm=" + String(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
  body += "\nmillis=" + String(millis()) + "\n";
  webServer.send(200, "text/plain", body);
}

/** @brief Answers web requests for /json with the readings as JSON. */
void handleHttpJson() {
  updatePanelReadings();
  String body;
  body.reserve(1400);
  body = "{";
  body += "\"uid\":\"" + String(NODE_UID) + "\",";
  body += "\"node_type\":\"" + String(NODE_TYPE) + "\",";
  body += "\"node_name\":\"" + String(NODE_NAME) + "\",";
  body += "\"node_model\":\"" + String(NODE_MODEL) + "\",";
  body += "\"fw_version\":\"" + String(FW_VERSION) + "\",";
  body += "\"protocol_version\":\"" + String(PROTOCOL_VERSION) + "\",";
  body += "\"adc_connected\":" + String(adsConnected ? 1 : 0) + ",";
  body += "\"panel_voltage_v\":";
  appendJsonNumberOrNull(body, panelReadings[0], true);

  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    const PanelReading& r = panelReadings[channel];
    body += ",\"panel_voltage_a" + String(channel) + "_v\":";
    appendJsonNumberOrNull(body, r, true);
    body += ",\"adc_voltage_a" + String(channel) + "_v\":";
    appendJsonNumberOrNull(body, r, false);
    body += ",\"voltage_ok_a" + String(channel) + "\":" + String(r.valid ? 1 : 0);
    body += ",\"saturated_a" + String(channel) + "\":" + String(r.saturated ? 1 : 0);
  }

  body += ",\"wifi\":" + String(WiFi.status() == WL_CONNECTED ? 1 : 0);
  body += ",\"ip\":\"" + WiFi.localIP().toString() + "\"";
  body += ",\"rssi_dbm\":" + String(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
  body += ",\"millis\":" + String(millis()) + "}";
  webServer.send(200, "application/json", body);
}

/**
 * @brief Sends the column names that describe each DAT line.
 *
 * @param client TCP client that receives the header.
 */
void sendTcpHeader(WiFiClient& client) {
  client.println("HDR,v2,panel_voltage_v,panel_voltage_a0_v,panel_voltage_a1_v,panel_voltage_a2_v,panel_voltage_a3_v,voltage_ok_a0,voltage_ok_a1,voltage_ok_a2,voltage_ok_a3,rssi_dbm");
}

/**
 * @brief Measures all panels and sends them as one DAT line.
 *
 * @param client TCP client that receives the sample.
 */
void sendTcpSample(WiFiClient& client) {
  updatePanelReadings();
  client.print("DAT,");
  printCsvVoltage(client, panelReadings[0]);
  client.print(",");
  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    printCsvVoltage(client, panelReadings[channel]);
    client.print(",");
  }
  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    client.print(panelReadings[channel].valid ? 1 : 0);
    client.print(",");
  }
  client.println(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
}

/**
 * @brief Sends the node's identity, ADC and network details.
 *
 * @param client TCP client that receives the reply.
 */
void sendTcpInfo(WiFiClient& client) {
  client.print("OK INFO uid=");
  client.print(NODE_UID);
  client.print(" node_type=");
  client.print(NODE_TYPE);
  client.print(" node_name=");
  client.print(NODE_NAME);
  client.print(" node_model=");
  client.print(NODE_MODEL);
  client.print(" fw=");
  client.print(FW_VERSION);
  client.print(" protocol=");
  client.print(PROTOCOL_VERSION);
  client.print(" sensors=ads1015_a0_a3 adc=");
  client.print(adsConnected ? "CONNECTED" : "DISCONNECTED");
  client.print(" adc_addr=0x");
  client.print(ADS_I2C_ADDRESS, HEX);
  client.print(" channels=A0-A3 ip=");
  client.print(WiFi.localIP());
  client.print(" rssi_dbm=");
  client.println(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
}

/**
 * @brief Measures all panels and sends the state of each one.
 *
 * @param client TCP client that receives the reply.
 */
void sendTcpStatus(WiFiClient& client) {
  updatePanelReadings();
  client.print("OK STATUS wifi=");
  client.print(WiFi.status() == WL_CONNECTED ? 1 : 0);
  client.print(" ads=");
  client.print(adsConnected ? 1 : 0);
  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    client.print(" a"); client.print(channel); client.print("_ok=");
    client.print(panelReadings[channel].valid ? 1 : 0);
  }
  for (size_t channel = 0; channel < PANEL_CHANNEL_COUNT; ++channel) {
    client.print(" a"); client.print(channel); client.print("_saturated=");
    client.print(panelReadings[channel].saturated ? 1 : 0);
  }
  client.print(" streaming=");
  client.println(tcpStreaming ? 1 : 0);
}

/**
 * @brief Reads one command line from a TCP client.
 *
 * @param client TCP client to read from.
 * @return Command in uppercase without surrounding spaces.
 */
String readTcpCommand(WiFiClient& client) {
  String command;
  while (client.available()) {
    const char character = static_cast<char>(client.read());
    if (character == '\r') continue;
    if (character == '\n') break;
    command += character;
  }
  command.trim();
  command.toUpperCase();
  return command;
}

/**
 * @brief Runs a BardBox TCP command and sends the reply.
 *
 * @param command Command in uppercase, such as READ.
 * @param client TCP client that receives the reply.
 */
void handleTcpCommand(const String& command, WiFiClient& client) {
  if (command.length() == 0) return;
  if (command == "PING") client.println("PONG");
  else if (command == "INFO") sendTcpInfo(client);
  else if (command == "STATUS") sendTcpStatus(client);
  else if (command == "HEADER") sendTcpHeader(client);
  else if (command == "READ") sendTcpSample(client);
  else if (command == "START") {
    tcpStreaming = true;
    lastTcpSampleMs = 0;
    client.println("OK START");
    sendTcpHeader(client);
  } else if (command == "STOP") {
    tcpStreaming = false;
    client.println("OK STOP");
  } else client.println("ERR UNKNOWN_CMD");
}

/** @brief Starts the TCP and web servers and prints their addresses. */
void startNetworkServices() {
  tcpServer.begin();
  tcpServer.setNoDelay(true);
  webServer.on("/", handleHttpRoot);
  webServer.on("/json", handleHttpJson);
  webServer.begin();
  Serial.print("TCP server: "); Serial.print(WiFi.localIP()); Serial.print(":"); Serial.println(TCP_SERVER_PORT_VALUE);
  Serial.print("HTTP status: http://"); Serial.print(WiFi.localIP()); Serial.println("/");
  Serial.print("HTTP JSON: http://"); Serial.print(WiFi.localIP()); Serial.println("/json");
}

/** @brief Connects to Wi-Fi, waiting up to 15 seconds, then starts the servers. */
void connectWifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.print("Connecting to Wi-Fi SSID: ");
  Serial.println(WIFI_SSID);
  Serial.print("Wi-Fi security: ");
  Serial.println(WIFI_HAS_PASSWORD ? "password" : "open");
  WiFi.mode(WIFI_STA);
  WiFi.persistent(false);
  WiFi.setAutoReconnect(true);

#if WIFI_HAS_PASSWORD
  WiFi.begin(WIFI_SSID, WIFI_PASS);
#else
  WiFi.begin(WIFI_SSID);
#endif

  const unsigned long startMs = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - startMs < 15000) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("=== WIFI CONNECTED ===");
    Serial.print("IP: "); Serial.println(WiFi.localIP());
    Serial.print("MAC: "); Serial.println(WiFi.macAddress());
    Serial.print("RSSI: "); Serial.println(WiFi.RSSI());
    startNetworkServices();
  } else {
    Serial.println("Wi-Fi connection failed; will retry.");
  }
}

/**
 * @brief Runs a command typed in the Serial Monitor.
 *
 * @param command Command text: READ, INFO or PING.
 */
void processSerialCommand(String command) {
  command.trim();
  command.toUpperCase();
  if (command == "READ") printSerialReading();
  else if (command == "INFO") printSerialInfo();
  else if (command == "PING") Serial.println("PONG");
  else if (command.length() > 0) Serial.println("ERR,UNKNOWN_COMMAND");
}

/** @brief Collects serial input and runs each completed line. */
void handleSerialCommands() {
  static String command;
  while (Serial.available() > 0) {
    const char character = static_cast<char>(Serial.read());
    if (character == '\n' || character == '\r') {
      if (command.length() > 0) {
        processSerialCommand(command);
        command = "";
      }
    } else command += character;
  }
}

/** @brief Starts the serial port, the ADC and Wi-Fi once at power-up. */
void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("=== BardBox Solar Wi-Fi Node Start ===");
  Serial.println("Serial commands: READ, INFO, PING");
  Wire.begin();
  Serial.print("Searching for ADS1015 at I2C address 0x");
  Serial.println(ADS_I2C_ADDRESS, HEX);
  adsConnected = ads.begin(ADS_I2C_ADDRESS);
  if (!adsConnected) {
    Serial.println("ERROR: ADS1015 not found.");
  } else {
    ads.setGain(GAIN_TWO);
    Serial.println("ADS1015 connected.");
    Serial.println("Gain: GAIN_TWO (+/-2.048 V).");
    Serial.println("Reading solar panels on channels A0-A3.");
    Serial.print("Samples per channel: "); Serial.println(ADC_SAMPLES_PER_READING);
    Serial.print("Nominal divider ratio: "); Serial.println(dividerRatio(0), 6);
    Serial.print("Nominal panel full-scale voltage: ");
    Serial.println(ADS_FULL_SCALE_V / dividerRatio(0), 3);
  }
  connectWifi();
}

/** @brief Handles serial, Wi-Fi, web and TCP work repeatedly. */
void loop() {
  handleSerialCommands();

  // if (lastSerialSampleMs == 0 || millis() - lastSerialSampleMs >= SAMPLE_INTERVAL_MS) {
  //   lastSerialSampleMs = millis();
  //   printSerialReading();
  // }

  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - lastWifiAttemptMs >= WIFI_RETRY_MS) {
      lastWifiAttemptMs = millis();
      Serial.println("Wi-Fi disconnected. Reconnecting...");
      connectWifi();
    }
    delay(5);
    return;
  }

  webServer.handleClient();
  WiFiClient newClient = tcpServer.available();
  if (newClient) {
    if (tcpClient && tcpClient.connected()) tcpClient.stop();
    tcpClient = newClient;
    tcpClient.setTimeout(50);
    Serial.println("TCP client connected.");
  }

  if (tcpClient && !tcpClient.connected()) {
    tcpClient.stop();
    tcpStreaming = false;
    Serial.println("TCP client disconnected.");
  }

  if (tcpClient && tcpClient.connected() && tcpClient.available()) {
    const String command = readTcpCommand(tcpClient);
    handleTcpCommand(command, tcpClient);
  }

  if (tcpStreaming && tcpClient && tcpClient.connected() &&
      (lastTcpSampleMs == 0 || millis() - lastTcpSampleMs >= SAMPLE_INTERVAL_MS)) {
    lastTcpSampleMs = millis();
    sendTcpSample(tcpClient);
  }

  delay(2);
}