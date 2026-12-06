#pragma once

#include "XPLMDefs.h"

typedef void* XPLMDataRef;

XPLM_API XPLMDataRef XPLMFindDataRef(const char* inDataRefName);
XPLM_API float XPLMGetDataf(XPLMDataRef inDataRef);
XPLM_API void XPLMSetDataf(XPLMDataRef inDataRef, float inValue);
XPLM_API int XPLMGetDatai(XPLMDataRef inDataRef);
XPLM_API void XPLMSetDatai(XPLMDataRef inDataRef, int inValue);
