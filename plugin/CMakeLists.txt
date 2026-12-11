# Каркас плагина ru-atc-traffic.
#
# Зависимости (закреплены коммитом сабмодуля, не скачиваются заново при сборке):
#   plugin/lib/XPMP2  TwinFan/XPMP2, тег v3.7.0. Так просит задача: сабмодуль.
#   plugin/lib/SDK     официальный X-Plane/xpsdk, тег xpsdk_4.4.0-r2.
# Копия SDK 4.3.0 внутри XPMP2 (plugin/lib/XPMP2/lib/SDK) сборке не нужна:
# XPlaneSDK_DIR указывает на plugin/lib/SDK.
# Макросы API — до XPLM400, как у самого XPMP2: заголовки 4.4, вызовов 4.4 нет.
# FMOD не включается.

cmake_minimum_required(VERSION 3.20)

# У генератора Visual Studio платформа по умолчанию — Win32.
# X-Plane 12 грузит только x64. Если -A не указан, просим x64 до project().
if(CMAKE_GENERATOR MATCHES "Visual Studio" AND NOT CMAKE_GENERATOR_PLATFORM)
  set(CMAKE_GENERATOR_PLATFORM "x64" CACHE STRING "X-Plane 12 is 64-bit" FORCE)
endif()

project(ru-atc-traffic LANGUAGES CXX)

if(WIN32 AND NOT CMAKE_SIZEOF_VOID_P EQUAL 8)
  message(FATAL_ERROR
    "Нужна 64-битная сборка. Повторите конфигурацию так: cmake -B build -S plugin -A x64")
endif()

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Debug or Release")
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/lib/XPMP2/CMakeLists.txt")
  message(FATAL_ERROR
    "Нет plugin/lib/XPMP2. Выполните: git submodule update --init --recursive")
endif()
if(NOT EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/lib/SDK/CHeaders/XPLM/XPLMDefs.h")
  message(FATAL_ERROR
    "Нет заголовков SDK в plugin/lib/SDK. Выполните: git submodule update --init --recursive")
endif()

# Пустая строка здесь заставила бы XPMP2 взять свою вложенную копию SDK.
if(NOT XPlaneSDK_DIR)
  set(XPlaneSDK_DIR "${CMAKE_CURRENT_SOURCE_DIR}/lib/SDK" CACHE PATH
    "Корень официального X-Plane SDK (CHeaders и Libraries)")
endif()

list(APPEND CMAKE_MODULE_PATH "${CMAKE_CURRENT_SOURCE_DIR}/lib/XPMP2/cmake")
find_package(XPlaneSDK REQUIRED)
if(WIN32 OR APPLE)
  find_package(XPlaneSDK REQUIRED COMPONENTS XPLM)
endif()

# XPMP2 на генераторе Visual Studio смотрит CMAKE_BUILD_TYPE один раз.
# Пустой тип (мультиконфиг) у них означает /MD, не /MDd.
if(MSVC)
  if(CMAKE_BUILD_TYPE MATCHES "Debug")
    set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreadedDebugDLL")
  else()
    set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreadedDLL")
  endif()
endif()

set(INCLUDE_FMOD_SOUND 0)
add_subdirectory(lib/XPMP2)

# Номер плагина — та же строка, что у программы. Второй копии в исходниках нет.
file(READ "${CMAKE_CURRENT_SOURCE_DIR}/../ru_atc/__init__.py" RU_ATC_INIT_TEXT)
string(REGEX MATCH "__version__ = \"([^\"]+)\"" _ru_atc_version_found "${RU_ATC_INIT_TEXT}")
if(NOT CMAKE_MATCH_1)
  message(FATAL_ERROR "В ru_atc/__init__.py нет строки __version__")
endif()
set(RU_ATC_VERSION "${CMAKE_MATCH_1}")
message(STATUS "Версия плагина из ru_atc/__init__.py: ${RU_ATC_VERSION}")
configure_file(
  "${CMAKE_CURRENT_SOURCE_DIR}/src/ru_atc_version.h.in"
  "${CMAKE_CURRENT_BINARY_DIR}/generated/ru_atc_version.h"
  @ONLY
)

add_library(ru-atc-protocol STATIC
  src/protocol_parse.cpp
  src/protocol_session.cpp
  src/protocol_emit.cpp
  src/protocol_queue.cpp
  src/udp_server.cpp
)
set_target_properties(ru-atc-protocol PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_include_directories(ru-atc-protocol PUBLIC
  "${CMAKE_CURRENT_SOURCE_DIR}/src"
  "${CMAKE_CURRENT_BINARY_DIR}/generated"
)
target_include_directories(ru-atc-protocol SYSTEM PUBLIC
  "${CMAKE_CURRENT_SOURCE_DIR}/third_party")
target_compile_features(ru-atc-protocol PUBLIC cxx_std_17)
if(MSVC)
  target_compile_options(ru-atc-protocol PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-protocol PRIVATE -Wall -Wextra -fvisibility=hidden)
endif()
if(WIN32)
  target_link_libraries(ru-atc-protocol PUBLIC ws2_32)
else()
  find_package(Threads REQUIRED)
  target_link_libraries(ru-atc-protocol PUBLIC Threads::Threads)
endif()

add_library(ru-atc-csl STATIC src/csl_scan.cpp)
set_target_properties(ru-atc-csl PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_include_directories(ru-atc-csl PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}/src")
target_compile_features(ru-atc-csl PUBLIC cxx_std_17)
if(MSVC)
  target_compile_options(ru-atc-csl PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-csl PRIVATE -Wall -Wextra -fvisibility=hidden)
endif()

add_library(ru-atc-ini STATIC src/ini_config.cpp)
# Статическая библиотека попадает в .xpl (shared). Без PIC GNU ld это отвергает.
set_target_properties(ru-atc-ini PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_include_directories(ru-atc-ini PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}/src")
target_compile_features(ru-atc-ini PUBLIC cxx_std_17)
if(MSVC)
  target_compile_options(ru-atc-ini PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-ini PRIVATE -Wall -Wextra -fvisibility=hidden)
endif()

add_library(ru-atc-traffic MODULE
  src/plugin.cpp
  src/stock_atc.cpp
  src/traffic_aircraft.cpp
  src/static_draw.cpp
)

target_include_directories(ru-atc-traffic PRIVATE ${XPlaneSDK_INCLUDE_DIRS})

target_compile_definitions(ru-atc-traffic PRIVATE
  XPLM200=1
  XPLM210=1
  XPLM300=1
  XPLM301=1
  XPLM303=1
  XPLM400=1
)
if(WIN32)
  target_compile_definitions(ru-atc-traffic PRIVATE IBM=1 WIN32_LEAN_AND_MEAN NOMINMAX)
elseif(APPLE)
  target_compile_definitions(ru-atc-traffic PRIVATE APL=1)
else()
  target_compile_definitions(ru-atc-traffic PRIVATE LIN=1)
endif()

if(MSVC)
  target_compile_options(ru-atc-traffic PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-traffic PRIVATE -Wall -Wextra -fvisibility=hidden)
endif()

target_link_libraries(ru-atc-traffic PRIVATE ru-atc-ini ru-atc-csl ru-atc-protocol XPMP2)

if(WIN32)
  target_link_libraries(ru-atc-traffic PRIVATE XPlaneSDK::XPLM ws2_32 iphlpapi)
  set(RU_ATC_BIN_DIR "win_x64")
elseif(APPLE)
  find_library(RU_ATC_IOKIT IOKit REQUIRED)
  find_library(RU_ATC_COREFOUNDATION CoreFoundation REQUIRED)
  target_link_libraries(ru-atc-traffic PRIVATE
    XPlaneSDK::XPLM
    ${RU_ATC_IOKIT}
    ${RU_ATC_COREFOUNDATION}
  )
  set(RU_ATC_BIN_DIR "mac_x64")
else()
  # На Linux импорт-библиотек нет: символы XPLM остаются неопределёнными
  # и находятся уже в процессе X-Plane.
  find_package(Threads REQUIRED)
  target_link_libraries(ru-atc-traffic PRIVATE Threads::Threads ${CMAKE_DL_LIBS})
  set(RU_ATC_BIN_DIR "lin_x64")
endif()

# Мультиконфиг-генератор не добавляет подкаталог конфигурации,
# если задано свойство именно для этой конфигурации.
set(_ru_atc_bin "${CMAKE_BINARY_DIR}/${RU_ATC_BIN_DIR}")
set_target_properties(ru-atc-traffic PROPERTIES
  PREFIX ""
  OUTPUT_NAME "ru-atc-traffic"
  SUFFIX ".xpl"
  LIBRARY_OUTPUT_DIRECTORY "${_ru_atc_bin}"
  RUNTIME_OUTPUT_DIRECTORY "${_ru_atc_bin}"
  ARCHIVE_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/lib"
)
foreach(_cfg DEBUG RELEASE RELWITHDEBINFO MINSIZEREL)
  set_target_properties(ru-atc-traffic PROPERTIES
    "LIBRARY_OUTPUT_DIRECTORY_${_cfg}" "${_ru_atc_bin}"
    "RUNTIME_OUTPUT_DIRECTORY_${_cfg}" "${_ru_atc_bin}"
    "ARCHIVE_OUTPUT_DIRECTORY_${_cfg}" "${CMAKE_BINARY_DIR}/lib"
  )
endforeach()

set(RU_ATC_PACKAGE "${CMAKE_BINARY_DIR}/package/ru-atc-traffic")
add_custom_command(TARGET ru-atc-traffic POST_BUILD
  COMMAND ${CMAKE_COMMAND} -E make_directory "${RU_ATC_PACKAGE}/${RU_ATC_BIN_DIR}"
  COMMAND ${CMAKE_COMMAND} -E copy "$<TARGET_FILE:ru-atc-traffic>"
          "${RU_ATC_PACKAGE}/${RU_ATC_BIN_DIR}/"
  COMMAND ${CMAKE_COMMAND} -E copy_directory
          "${CMAKE_CURRENT_SOURCE_DIR}/lib/XPMP2/Resources"
          "${RU_ATC_PACKAGE}/Resources"
  COMMAND ${CMAKE_COMMAND} -E copy
          "${CMAKE_CURRENT_SOURCE_DIR}/ru-atc-traffic.ini"
          "${RU_ATC_PACKAGE}/ru-atc-traffic.ini"
  COMMAND ${CMAKE_COMMAND} -E copy
          "${CMAKE_CURRENT_SOURCE_DIR}/ru-atc-traffic.cfg"
          "${RU_ATC_PACKAGE}/ru-atc-traffic.cfg"
  COMMAND ${CMAKE_COMMAND} -E copy_directory
          "${CMAKE_CURRENT_SOURCE_DIR}/csl/fallback"
          "${RU_ATC_PACKAGE}/fallback"
  COMMAND ${CMAKE_COMMAND} -E make_directory "${RU_ATC_PACKAGE}/csl"
  COMMAND ${CMAKE_COMMAND} -E copy
          "${CMAKE_CURRENT_SOURCE_DIR}/csl/README.txt"
          "${RU_ATC_PACKAGE}/csl/README.txt"
  COMMAND ${CMAKE_COMMAND} -E make_directory "${RU_ATC_PACKAGE}/licenses"
  COMMAND ${CMAKE_COMMAND} -E copy
          "${CMAKE_CURRENT_SOURCE_DIR}/lib/XPMP2/LICENSE"
          "${RU_ATC_PACKAGE}/licenses/XPMP2-MIT.txt"
  COMMAND ${CMAKE_COMMAND} -E copy
          "${CMAKE_CURRENT_SOURCE_DIR}/lib/SDK/license.txt"
          "${RU_ATC_PACKAGE}/licenses/X-Plane-SDK-license.txt"
  COMMAND ${CMAKE_COMMAND} -E copy
          "${CMAKE_CURRENT_SOURCE_DIR}/third_party/nlohmann/LICENSE.MIT"
          "${RU_ATC_PACKAGE}/licenses/nlohmann-json-MIT.txt"
  COMMENT "Собрать папку плагина для Resources/plugins"
  VERBATIM
)

add_executable(ru-atc-ini-test tests/ini_config_test.cpp)
target_link_libraries(ru-atc-ini-test PRIVATE ru-atc-ini)

add_executable(ru-atc-csl-test tests/csl_scan_test.cpp)
target_link_libraries(ru-atc-csl-test PRIVATE ru-atc-csl)
if(MSVC)
  target_compile_options(ru-atc-csl-test PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-csl-test PRIVATE -Wall -Wextra)
endif()

add_executable(ru-atc-protocol-test tests/protocol_test.cpp)
target_link_libraries(ru-atc-protocol-test PRIVATE ru-atc-protocol ru-atc-ini)
file(TO_CMAKE_PATH "${CMAKE_CURRENT_SOURCE_DIR}/protocol/v1" RU_ATC_PROTOCOL_DIR)
file(TO_CMAKE_PATH "${CMAKE_CURRENT_SOURCE_DIR}/../ru_atc/__init__.py" RU_ATC_INIT_PY)
target_compile_definitions(ru-atc-protocol-test PRIVATE
  "RU_ATC_PROTOCOL_DIR=\"${RU_ATC_PROTOCOL_DIR}\""
  "RU_ATC_INIT_PY=\"${RU_ATC_INIT_PY}\"")
if(MSVC)
  target_compile_options(ru-atc-protocol-test PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-protocol-test PRIVATE -Wall -Wextra)
endif()
file(TO_CMAKE_PATH "${CMAKE_CURRENT_SOURCE_DIR}/ru-atc-traffic.ini" RU_ATC_INI_SAMPLE_PATH)
target_compile_definitions(ru-atc-ini-test PRIVATE
  "RU_ATC_INI_SAMPLE=\"${RU_ATC_INI_SAMPLE_PATH}\"")
if(MSVC)
  target_compile_options(ru-atc-ini-test PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-ini-test PRIVATE -Wall -Wextra)
endif()

enable_testing()
add_executable(ru-atc-stock-atc-test
  tests/stock_atc_test.cpp
  tests/xplm_stub.cpp
  src/stock_atc.cpp
)
target_include_directories(ru-atc-stock-atc-test PRIVATE
  "${CMAKE_CURRENT_SOURCE_DIR}/tests/xplm_stub"
  "${CMAKE_CURRENT_SOURCE_DIR}/src"
  "${CMAKE_CURRENT_BINARY_DIR}/generated"
)
target_link_libraries(ru-atc-stock-atc-test PRIVATE ru-atc-ini)
target_compile_features(ru-atc-stock-atc-test PRIVATE cxx_std_17)
if(MSVC)
  target_compile_options(ru-atc-stock-atc-test PRIVATE /W4 /utf-8 /EHsc)
else()
  target_compile_options(ru-atc-stock-atc-test PRIVATE -Wall -Wextra)
endif()

add_test(NAME ini_config COMMAND ru-atc-ini-test)
add_test(NAME csl_scan COMMAND ru-atc-csl-test)
add_test(NAME protocol COMMAND ru-atc-protocol-test)
add_test(NAME stock_atc COMMAND ru-atc-stock-atc-test)
