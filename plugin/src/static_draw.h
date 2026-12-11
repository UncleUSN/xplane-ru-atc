// Статичные борта библиотеки X-Plane, когда пакетов CSL нет.
// Рисует XPLMInstance без dataref анимации. Вызовы XPLM — только с главного потока.

#pragma once

#include "protocol_types.h"

#include <memory>
#include <string>
#include <vector>

namespace ruatc {

class StaticDraw {
public:
    explicit StaticDraw(std::string plugin_root);
    ~StaticDraw();

    StaticDraw(const StaticDraw&) = delete;
    StaticDraw& operator=(const StaticDraw&) = delete;

    void Update(const std::string& id, const std::string& icao, const RenderPose& pose);
    void Retain(const std::vector<std::string>& ids);
    void Shutdown();

private:
    struct LoadJob;
    struct Plane;
    struct ObjectSlot;

    void Request(const std::string& path);
    void OnLoaded(const std::string& path, void* object);
    void EnsureInstance(Plane& plane);
    void Apply(Plane& plane);
    void DestroyInstance(Plane& plane);

    std::string local_;
    void* probe_ = nullptr;
    std::shared_ptr<bool> alive_;
    // Указатели на карты живут в cpp: заголовок не тянет XPLM и контейнеры реализации.
    struct State;
    std::unique_ptr<State> state_;
};

}  // namespace ruatc
