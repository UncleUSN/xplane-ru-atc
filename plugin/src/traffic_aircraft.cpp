#include "traffic_aircraft.h"

#include "XPLMScenery.h"

namespace ruatc {
namespace {

PoseSink* gSink = nullptr;

// Как у StaticDraw: проба чуть выше модели, чтобы луч шёл вниз к перрону,
// а не начинался с километра и не цеплял крышу терминала.
constexpr float kProbeAboveM = 5.f;
// Пока кинематика не набрала эту высоту над последней земной, Y ведём
// от рельефа, а не от alt_ft apt.dat.
constexpr double kLiftoffHoldFt = 80.0;
constexpr double kFtToM = 0.3048;

}

void SetPoseSink(PoseSink* sink) {
    gSink = sink;
}

TrafficAircraft::TrafficAircraft(const std::string& id, const std::string& icao,
                                 const std::string& airline, const std::string& livery,
                                 std::uint32_t mode_s, const std::string& callsign,
                                 const RenderPose& pose)
    : XPMP2::Aircraft(icao, airline, livery, mode_s, "", callsign), id_(id) {
    label = callsign;
    // Режим ответчика не трогаем: у XPMP2 по умолчанию Mode C, иначе борт не попадёт на TCAS.
    Apply(pose);
}

void TrafficAircraft::UpdatePosition(float /*elapsed*/, int /*counter*/) {
    if (gSink == nullptr) {
        return;
    }
    RenderPose pose;
    if (!gSink->PoseFor(id_, pose)) {
        return;
    }
    Apply(pose);
}

void TrafficAircraft::Apply(const RenderPose& pose) {
    // XPMP2 3.7.0: третий аргумент SetLocation — футы MSL. Библиотека сама
    // умножает его на 0.3048 и отдаёт метры в XPLMWorldToLocal.
    SetLocation(pose.lat, pose.lon, pose.alt_ft);
    SetHeading(static_cast<float>(pose.heading));
    SetPitch(static_cast<float>(pose.pitch));
    SetRoll(static_cast<float>(pose.roll));
    // SetOnGrnd флаг земли не ставит. Y-пробу XPMP2 делает по bClampToGround,
    // и он равен on_ground: на земле борт поднимается до рельефа, в воздухе нет.
    SetOnGrnd(pose.on_ground);
    // XPMP2 зовёт ClampToGround() уже после UpdatePosition и только поднимает
    // борт, если drawInfo.y ниже рельефа. На земле apt.dat часто выше сетки
    // (UUEE 628 ft), поэтому сами ставим модель на пробу. Удалось — clamp
    // выключаем, иначе XPMP2 оставил бы висеть. Не удалось — fallback clamp.
    if (pose.on_ground) {
        const bool snapped = SnapToTerrain();
        bClampToGround = !snapped;
        if (snapped) {
            have_ground_y_ = true;
            last_ground_y_ = drawInfo.y;
            last_ground_alt_ft_ = pose.alt_ft;
        }
    } else {
        bClampToGround = false;
        HoldAfterLiftoff(pose);
    }
    // SamplePose уже довёл доли до промежуточного значения. Сюда прыжок цели не попадает.
    SetGearRatio(static_cast<float>(pose.gear));
    SetFlapRatio(static_cast<float>(pose.flaps));
    SetSpoilerRatio(static_cast<float>(pose.spoilers));
    SetSpeedbrakeRatio(static_cast<float>(pose.speedbrakes));
    SetSlatRatio(static_cast<float>(pose.slats));
    SetThrustRatio(static_cast<float>(pose.thrust));
    SetReversDeployRatio(static_cast<float>(pose.reverse));
    SetThrustReversRatio(static_cast<float>(pose.reverse));
    SetNoseWheelAngle(static_cast<float>(pose.nose_wheel_deg));
    SetLightsTaxi(pose.light_taxi);
    SetLightsLanding(pose.light_landing);
    SetLightsBeacon(pose.light_beacon);
    SetLightsStrobe(pose.light_strobe);
    SetLightsNav(pose.light_nav);
}

bool TrafficAircraft::SnapToTerrain() {
    // hProbe уже есть у XPMP2::Aircraft: создаётся здесь или в ClampToGround
    // и освобождается в деструкторе Aircraft. Отдельный probe на кадр не нужен.
    if (hProbe == nullptr) {
        hProbe = XPLMCreateProbe(xplm_ProbeY);
    }
    if (hProbe == nullptr) {
        return false;
    }
    XPLMProbeInfo_t info{};
    info.structSize = sizeof(info);
    const XPLMProbeResult hit = XPLMProbeTerrainXYZ(
        hProbe, drawInfo.x, drawInfo.y + kProbeAboveM, drawInfo.z, &info);
    if (hit != xplm_ProbeHitTerrain) {
        return false;
    }
    drawInfo.y = info.locationY + GetVertOfs();
    return true;
}

void TrafficAircraft::HoldAfterLiftoff(const RenderPose& pose) {
    if (!have_ground_y_) {
        return;
    }
    const double climbed_ft = pose.alt_ft - last_ground_alt_ft_;
    if (climbed_ft >= kLiftoffHoldFt) {
        have_ground_y_ = false;
        return;
    }
    const float held = last_ground_y_ + static_cast<float>(climbed_ft * kFtToM);
    // Набор от рельефа. Если кинематика уже выше этой точки, не опускаем:
    // иначе после набора снова прижмём к последней земной высоте.
    if (drawInfo.y < held) {
        drawInfo.y = held;
    } else if (climbed_ft < 15.0) {
        // Первые футы после отрыва: apt.dat часто выше сетки, иначе скачок вверх.
        drawInfo.y = held;
    }
}

}  // namespace ruatc
