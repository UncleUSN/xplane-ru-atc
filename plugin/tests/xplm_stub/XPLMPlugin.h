#pragma once

#include "XPLMDefs.h"

XPLM_API XPLMPluginID XPLMGetMyID(void);
XPLM_API void XPLMGetPluginInfo(
    XPLMPluginID inPlugin,
    char* outName,
    char* outFilePath,
    char* outSignature,
    char* outDescription);
