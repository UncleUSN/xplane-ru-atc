#include "static_draw.h"

#include "csl_scan.h"
#include "protocol_limits.h"

#include "XPLMGraphics.h"
#include "XPLMInstance.h"
#include "XPLMScenery.h"
#include "XPLMUtilities.h"

#include <map>
#include <memory>
#include <set>
#include <utility>
#include <vector>

namespace ruatc {
namespace {

void Log(const std::string& text) {
    const std::string line = std::string(kLogPrefix) + ": " + text + "\n";
    XPLMDebugString(line.c_str());
}

const char* kNoDatarefs[] = {nullptr};

}  // namespace

struct StaticDraw::ObjectSlot {
    XPLMObjectRef object = nullptr;
    bool pending = false;
    bool failed = false;
    bool logged = false;
};

struct StaticDraw::Plane {
    std::string icao;
    std::string path;
    bool used_local = false;
    XPLMInstanceRef instance = nullptr;
    RenderPose pose{};
    bool have_pose = false;
};

struct StaticDraw::State {
    std::map<std::string, ObjectSlot> objects;
    std::map<std::string, Plane> planes;
};

struct StaticDraw::LoadJob {
    std::shared_ptr<bool> alive;
    StaticDraw* draw = nullptr;
    std::string path;
};

StaticDraw::StaticDraw(std::string plugin_root)
    : local_(FallbackObjectRelative(plugin_root)),
      alive_(std::make_shared<bool>(true)),
      state_(std::make_unique<State>()) {
    probe_ = XPLMCreateProbe(xplm_ProbeY);
}

StaticDraw::~StaticDraw() {
    Shutdown();
}

void StaticDraw::Shutdown() {
    if (alive_) {
        *alive_ = false;
    }
    if (!state_) {
        return;
    }
    for (auto& item : state_->planes) {
        DestroyInstance(item.second);
    }
    state_->planes.clear();
    for (auto& item : state_->objects) {
        if (item.second.object != nullptr) {
            XPLMUnloadObject(item.second.object);
            item.second.object = nullptr;
        }
    }
    state_->objects.clear();
    if (probe_ != nullptr) {
        XPLMDestroyProbe(static_cast<XPLMProbeRef>(probe_));
        probe_ = nullptr;
    }
    state_.reset();
}

void StaticDraw::Request(const std::string& path) {
    if (!state_ || path.empty() || !alive_ || !*alive_) {
        return;
    }
    ObjectSlot& slot = state_->objects[path];
    if (slot.pending || slot.object != nullptr || slot.failed) {
        return;
    }
    slot.pending = true;
    auto* job = new LoadJob{alive_, this, path};
    XPLMLoadObjectAsync(path.c_str(),
                        [](XPLMObjectRef object, void* refcon) {
                            std::unique_ptr<LoadJob> job(static_cast<LoadJob*>(refcon));
                            if (!job || !job->alive || !*job->alive || job->draw == nullptr) {
                                if (object != nullptr) {
                                    XPLMUnloadObject(object);
                                }
                                return;
                            }
                            job->draw->OnLoaded(job->path, object);
                        },
                        job);
}

void StaticDraw::OnLoaded(const std::string& path, void* object) {
    if (!state_) {
        if (object != nullptr) {
            XPLMUnloadObject(static_cast<XPLMObjectRef>(object));
        }
        return;
    }
    ObjectSlot& slot = state_->objects[path];
    slot.pending = false;
    slot.object = static_cast<XPLMObjectRef>(object);
    slot.failed = slot.object == nullptr;
    if (slot.failed) {
        if (!slot.logged) {
            Log("статичная модель не открылась: " + path);
            slot.logged = true;
        }
        if (!local_.empty() && local_ != path) {
            for (auto& item : state_->planes) {
                Plane& plane = item.second;
                if (plane.path == path && !plane.used_local) {
                    plane.used_local = true;
                    plane.path = local_;
                    Request(local_);
                }
            }
        }
        return;
    }
    for (auto& item : state_->planes) {
        if (item.second.path == path) {
            EnsureInstance(item.second);
        }
    }
}

void StaticDraw::EnsureInstance(Plane& plane) {
    if (plane.instance != nullptr || !state_) {
        return;
    }
    const auto it = state_->objects.find(plane.path);
    if (it == state_->objects.end() || it->second.object == nullptr) {
        return;
    }
    plane.instance = XPLMCreateInstance(it->second.object, kNoDatarefs);
    if (plane.instance == nullptr) {
        Log("XPLMCreateInstance не создал борт");
        return;
    }
    if (plane.have_pose) {
        Apply(plane);
    }
}

void StaticDraw::Apply(Plane& plane) {
    if (plane.instance == nullptr) {
        return;
    }
    const double alt_m = plane.pose.alt_ft * 0.3048;
    double x = 0;
    double y = 0;
    double z = 0;
    XPLMWorldToLocal(plane.pose.lat, plane.pose.lon, alt_m, &x, &y, &z);
    if (plane.pose.on_ground && probe_ != nullptr) {
        // Проба идёт только вниз. Старт чуть выше борта: если начать с километра,
        // луч сначала попадёт в крышу терминала, а не в перрон. Пяти метров хватает,
        // чтобы поднять модель, которая на несколько метров ниже сетки, и не задеть
        // кровлю. Выше борта проба не смотрит — это не Y-проба XPMP2 «только если ниже»:
        // у статичного объекта начало координат на колёсах, его надо поставить на сетку.
        XPLMProbeInfo_t info{};
        info.structSize = sizeof(info);
        const XPLMProbeResult hit = XPLMProbeTerrainXYZ(
            static_cast<XPLMProbeRef>(probe_), static_cast<float>(x), static_cast<float>(y) + 5.f,
            static_cast<float>(z), &info);
        if (hit == xplm_ProbeHitTerrain) {
            y = info.locationY;
        }
    }
    XPLMDrawInfo_t draw{};
    draw.structSize = sizeof(draw);
    draw.x = static_cast<float>(x);
    draw.y = static_cast<float>(y);
    draw.z = static_cast<float>(z);
    draw.pitch = static_cast<float>(plane.pose.pitch);
    draw.heading = static_cast<float>(plane.pose.heading);
    draw.roll = static_cast<float>(plane.pose.roll);
    // Шасси, закрылки, спойлеры, реверс и огни сюда не входят: у статичной
    // модели нет dataref, и запасной режим их просто не рисует.
    // Нет dataref — объект не анимируется. Указатель всё равно ненулевой:
    // до X-Plane 11.50 пустой список dataref не принимал NULL.
    const float unused = 0.f;
    XPLMInstanceSetPosition(plane.instance, &draw, &unused);
}

void StaticDraw::DestroyInstance(Plane& plane) {
    if (plane.instance != nullptr) {
        XPLMDestroyInstance(plane.instance);
        plane.instance = nullptr;
    }
}

void StaticDraw::Update(const std::string& id, const std::string& icao, const RenderPose& pose) {
    if (!state_ || id.empty()) {
        return;
    }
    Plane& plane = state_->planes[id];
    plane.pose = pose;
    plane.have_pose = true;
    const std::string library = FallbackLibraryObject(icao);
    if (plane.icao != icao) {
        DestroyInstance(plane);
        plane.icao = icao;
        plane.used_local = false;
        plane.path = library;
    }
    const auto slot = state_->objects.find(plane.path);
    if (slot != state_->objects.end() && slot->second.failed && !plane.used_local && !local_.empty() &&
        local_ != plane.path) {
        plane.used_local = true;
        plane.path = local_;
    }
    Request(plane.path);
    EnsureInstance(plane);
    if (plane.instance != nullptr) {
        Apply(plane);
    }
}

void StaticDraw::Retain(const std::vector<std::string>& ids) {
    if (!state_) {
        return;
    }
    const std::set<std::string> keep(ids.begin(), ids.end());
    for (auto it = state_->planes.begin(); it != state_->planes.end();) {
        if (keep.find(it->first) == keep.end()) {
            DestroyInstance(it->second);
            it = state_->planes.erase(it);
        } else {
            ++it;
        }
    }
}

}  // namespace ruatc
