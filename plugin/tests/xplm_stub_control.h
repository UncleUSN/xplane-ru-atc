#pragma once

// Рычаги заглушки XPLM для теста восстановления штатного ATC.

void StubReset();
void StubSetRadio(float value);
float StubRadio();
void StubSetAtis(int value);
int StubAtis();
void StubSetAircraft(int total, int active, int controller);
int StubActive();
int StubController();
void StubSetAcquireOk(bool ok);
int StubSetCountCalls();
int StubLastSetCount();
int StubAcquireCalls();
void StubResetCalls();
void StubSetDatarefs(bool present);
