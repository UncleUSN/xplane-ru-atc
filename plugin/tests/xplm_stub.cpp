#include "XPLMDataAccess.h"
#include "XPLMPlanes.h"
#include "XPLMPlugin.h"
#include "XPLMUtilities.h"
#include "xplm_stub_control.h"

#include <cstring>

namespace {

float g_radio = 1.f;
int g_atis = 1;
int g_total = 1;
int g_active = 1;
int g_controller = XPLM_NO_PLUGIN_ID;
bool g_acquire_ok = true;
int g_set_calls = 0;
int g_last_set = 0;
int g_acquire_calls = 0;
bool g_refs = true;
int g_radio_token = 1;
int g_atis_token = 2;
constexpr int kMyId = 42;

}  // namespace

void StubReset() {
    g_radio = 1.f;
    g_atis = 1;
    g_total = 1;
    g_active = 1;
    g_controller = XPLM_NO_PLUGIN_ID;
    g_acquire_ok = true;
    g_set_calls = 0;
    g_last_set = 0;
    g_acquire_calls = 0;
    g_refs = true;
}

void StubSetRadio(float value) { g_radio = value; }
float StubRadio() { return g_radio; }
void StubSetAtis(int value) { g_atis = value; }
int StubAtis() { return g_atis; }

void StubSetAircraft(int total, int active, int controller) {
    g_total = total;
    g_active = active;
    g_controller = controller;
}

int StubActive() { return g_active; }
int StubController() { return g_controller; }
void StubSetAcquireOk(bool ok) { g_acquire_ok = ok; }
int StubSetCountCalls() { return g_set_calls; }
int StubLastSetCount() { return g_last_set; }
int StubAcquireCalls() { return g_acquire_calls; }

void StubResetCalls() {
    g_set_calls = 0;
    g_last_set = 0;
    g_acquire_calls = 0;
}

void StubSetDatarefs(bool present) { g_refs = present; }

XPLMDataRef XPLMFindDataRef(const char* inDataRefName) {
    if (!g_refs || inDataRefName == nullptr) {
        return nullptr;
    }
    if (std::strcmp(inDataRefName, "sim/operation/sound/radio_volume_ratio") == 0) {
        return &g_radio_token;
    }
    if (std::strcmp(inDataRefName, "sim/atc/atis_enabled") == 0) {
        return &g_atis_token;
    }
    return nullptr;
}

float XPLMGetDataf(XPLMDataRef inDataRef) {
    if (inDataRef == &g_radio_token) {
        return g_radio;
    }
    return 0.f;
}

void XPLMSetDataf(XPLMDataRef inDataRef, float inValue) {
    if (inDataRef == &g_radio_token) {
        g_radio = inValue;
    }
}

int XPLMGetDatai(XPLMDataRef inDataRef) {
    if (inDataRef == &g_atis_token) {
        return g_atis;
    }
    return 0;
}

void XPLMSetDatai(XPLMDataRef inDataRef, int inValue) {
    if (inDataRef == &g_atis_token) {
        g_atis = inValue;
    }
}

void XPLMCountAircraft(int* outTotalAircraft, int* outActiveAircraft, XPLMPluginID* outController) {
    if (outTotalAircraft != nullptr) {
        *outTotalAircraft = g_total;
    }
    if (outActiveAircraft != nullptr) {
        *outActiveAircraft = g_active;
    }
    if (outController != nullptr) {
        *outController = g_controller;
    }
}

int XPLMAcquirePlanes(char** /*inAircraft*/, XPLMPlanesAvailable_f /*inCallback*/, void* /*inRefcon*/) {
    ++g_acquire_calls;
    if (!g_acquire_ok) {
        return 0;
    }
    if (g_controller != XPLM_NO_PLUGIN_ID && g_controller != kMyId) {
        return 0;
    }
    g_controller = kMyId;
    return 1;
}

void XPLMReleasePlanes(void) {
    if (g_controller == kMyId) {
        g_controller = XPLM_NO_PLUGIN_ID;
    }
}

void XPLMSetActiveAircraftCount(int inCount) {
    ++g_set_calls;
    g_last_set = inCount;
    g_active = inCount;
}

XPLMPluginID XPLMGetMyID(void) { return kMyId; }

void XPLMGetPluginInfo(
    XPLMPluginID /*inPlugin*/,
    char* outName,
    char* /*outFilePath*/,
    char* /*outSignature*/,
    char* /*outDescription*/) {
    if (outName != nullptr) {
        std::strncpy(outName, "LiveTraffic", 255);
        outName[255] = '\0';
    }
}

void XPLMDebugString(const char* /*inString*/) {}
