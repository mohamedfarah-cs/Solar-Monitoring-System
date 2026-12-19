/**
 * @file secrets.example.h
 * @brief Example node identity, Wi-Fi and network settings.
 *
 * Copy this file to src/secrets.h before building.
 * Never commit src/secrets.h to Git.
 *
 * @author Mohamed Farah
 */

#pragma once

// -----------------------------------------------------------------------------
// BardBox node identity
// -----------------------------------------------------------------------------
// Change XXX to the assigned node number, for example bb-solar-pnl-001.
#define NODE_UID "bb-solar-pnl-XXX"
#define NODE_NAME "BardBox Solar Panel Node"

// -----------------------------------------------------------------------------
// Wi-Fi configuration
// -----------------------------------------------------------------------------
// Set to 1 for secured Wi-Fi, or 0 for an open network.
#define WIFI_HAS_PASSWORD 1
#define WIFI_SSID "YOUR_WIFI_SSID"
#define WIFI_PASS "YOUR_WIFI_PASSWORD"

// -----------------------------------------------------------------------------
// Network services
// -----------------------------------------------------------------------------
// The Raspberry Pi connects to this TCP port and sends BardBox commands.
#define TCP_SERVER_PORT_VALUE 1234

// Browser-readable status endpoints: / and /json
#define HTTP_SERVER_PORT_VALUE 80
