// Борт XPMP2. Поза приходит из полётного цикла, UpdatePosition только рисует её.

#pragma once

#include "protocol_types.h"

#include "XPMPAircraft.h"

#include <string>

namespace ruatc {

class PoseSink {
public:
    virtual ~PoseSink() = default;
    virtual bool PoseFor(const std::string& id, RenderPose& out) = 0;
};

void SetPoseSink(PoseSink* sink);

class TrafficAircraft : public XPMP2::Aircraft {
public:
    TrafficAircraft(const std::string& id, const std::string& icao, const std::string& airline,
                    const std::string& livery, std::uint32_t mode_s, const std::string& callsign,
                    const RenderPose& pose);

    void UpdatePosition(float elapsed, int counter) override;
    const std::string& Id() const { return id_; }

private:
    void Apply(const RenderPose& pose);
    // Ставит drawInfo.y на рельеф + GetVertOfs(). false — проба не удалась.
    bool SnapToTerrain();
    // После отрыва держит набор от последней земной Y, пока кинематика
    // ещё на высоте apt.dat: иначе борт прыгает с рельефа на превышение поля.
    void HoldAfterLiftoff(const RenderPose& pose);

    std::string id_;
    bool have_ground_y_ = false;
    float last_ground_y_ = 0.f;
    double last_ground_alt_ft_ = 0.0;
};

}  // namespace ruatc
