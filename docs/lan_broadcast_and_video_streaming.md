# 로컬 네트워크 브로드캐스트(UDP 7705), 리얼리티뷰(UDP 7707/7708 · :7001), 온디맨드 실시간 영상 스트리밍 명세

이 문서는 carrotpilot(`grt-wip-test`)이 로컬 네트워크(LAN)에서 송신하는 **UDP `7705` 브로드캐스트(및 연동 포트 `7706`)**, 안드로이드 앱 3D 렌더링용 **리얼리티뷰 실시간 씬 스트림(`UDP 7707` 유니캐스트 / `UDP 7708` Jetson 보조 비전 / `:7001` HTTP·SSE)**, 그리고 외부 클라이언트가 접속할 때만 송신하는 **온디맨드 실시간 주행영상 스트리밍 경로 3가지**의 프로토콜·와이어 포맷·동작 조건·알려진 이슈를 소스 코드 및 실기기(`comma mici`) 기준으로 정리한 기술 레퍼런스입니다.

> **핵심 요약**
> - 수신자 없이 로컬망에 영상을 상시 뿌리는(UDP 브로드캐스트형) 영상 송신 로직은 **없습니다.**
> - 상시 로컬망 브로드캐스트는 **UDP `7705` JSON**(기기/주행 요약 + 리얼리티뷰 포트 광고 + 내비 수신기 탐색 비콘)만 동작합니다.
> - **리얼리티뷰(Reality View) 3D 씬 데이터**는 **구독자가 있을 때만** `UDP 7707` **유니캐스트**(JSON 또는 `RVB1` 초경량 바이너리, 평균 `178 ~ 270 B @ 20Hz`) 또는 `:7001/api/reality_view/*` **HTTP/SSE**(내부망·Tailscale 공용)로 전송됩니다. 미구독 시 CPU/네트워크 부하는 **`0`**입니다.
> - 실시간 주행영상은 모두 **클라이언트가 요청/접속할 때만 전송되는 온디맨드 방식**이며, 현재 실기기(native `carrot-web`)에서는 `:7000` WebSocket 경로만 활성 상태입니다.

---

## 목차

1. [전체 구조 및 포트 한눈에 보기](#1-전체-구조-및-포트-한눈에-보기)
2. [UDP `7705` 브로드캐스트 (상시 송신) 및 `7706` 연동](#2-udp-7705-브로드캐스트-상시-송신-및-7706-연동)
   - [2.1 `carrot_man.py` — 기기 상태·주행 요약 (`navi_debug: 0`)](#21-carrot_manpy--기기-상태주행-요약-navi_debug-0)
   - [2.2 `carrot_navi.py` — 내비 수신기 탐색 비콘 (`navi_debug: 1`)](#22-carrot_navipy--내비-수신기-탐색-비콘-navi_debug-1)
   - [2.3 짝이 되는 수신 포트: UDP `7706` (`CarrotServ.update`)](#23-짝이-되는-수신-포트-udp-7706-carrotservupdate)
   - [2.4 실측 캡처 및 확인된 버그/특이점](#24-실측-캡처-및-확인된-버그특이점)
3. [온디맨드 실시간 영상 스트리밍 경로 3가지](#3-온디맨드-실시간-영상-스트리밍-경로-3가지)
   - [3.1 경로 1: Carrot Web `:7000` WebSocket (현재 활성 · 권장)](#31-경로-1-carrot-web-7000-websocket-현재-활성--권장)
   - [3.2 경로 2: Carrot Vision WebRTC `:5001` (구형 웹 모드 · 현재 비활성)](#32-경로-2-carrot-vision-webrtc-5001-구형-웹-모드--현재-비활성)
   - [3.3 경로 3: Xiaoge 데이터/비전 서버 (`TCP 7711` + `HTTP 8082`, 현재 비활성)](#33-경로-3-xiaoge-데이터비전-서버-tcp-7711--http-8082-현재-비활성)
4. [리얼리티뷰(Reality View) 실시간 3D 씬 스트리밍 명세 (`UDP 7707` / `7708` / `:7001`)](#4-리얼리티뷰reality-view-실시간-3d-씬-스트리밍-명세-udp-7707--7708--7001)
   - [4.1 아키텍처 개요 (콤마 단독 vs `+ Jetson` · 미구독 시 부하 0)](#41-아키텍처-개요-콤마-단독-vs--jetson--미구독-시-부하-0)
   - [4.2 통일 3D 좌표계 및 코드표 (객체 클래스·노면 화살표·신호등)](#42-통일-3d-좌표계-및-코드표-객체-클래스노면-화살표신호등)
   - [4.3 탐색 → 구독/Keepalive → 해제 프로토콜 (`UDP 7707` / `7706`)](#43-탐색--구독keepalive--해제-프로토콜-udp-7707--7706)
   - [4.4 JSON 포맷 (`format: "json"`, `navi_debug: 2`)](#44-json-포맷-format-json-navi_debug-2)
   - [4.5 `RVB1` 바이너리 포맷 (`format: "rvb1"`, 권장 · Little-Endian)](#45-rvb1-바이너리-포맷-format-rvb1-권장--little-endian)
   - [4.6 HTTP Snapshot / SSE 경로 (`:7001`, LAN · Tailscale 공용)](#46-http-snapshot--sse-경로-7001-lan--tailscale-공용)
   - [4.7 Jetson 보조 비전 피더 규격 (`UDP 7708`) 및 빅모델 보호 정책](#47-jetson-보조-비전-피더-규격-udp-7708-및-빅모델-보호-정책)
   - [4.8 안드로이드(Kotlin) 최소 연동 예제 및 60~120fps 보간 팁](#48-안드로이드kotlin-최소-연동-예제-및-60120fps-보간-팁)
5. [녹화 영상·기타 로컬 탐색/외부 보고 경로](#5-녹화-영상기타-로컬-탐색외부-보고-경로)
6. [클라이언트 연동 가이드 (최소 예제)](#6-클라이언트-연동-가이드-최소-예제)
7. [보안 및 네트워크 주의사항](#7-보안-및-네트워크-주의사항)

---

## 1. 전체 구조 및 포트 한눈에 보기

```mermaid
flowchart LR
  subgraph Device["comma 기기 (예: 192.168.1.124)"]
    CM["carrot_man.py"]
    RV["RealityViewServer"]
    CW7001["creep_fix_web.py (:7001)"]
    CN["carrot_navi.py"]
    CW["carrot-web native (:7000)"]
    WR["carrot_webrtcd (:5001)"]
    XG["xiaoge_data.py (:7711 / :8082)"]
    CP["cweb_push.py"]
    AV["avahi-daemon (:5353)"]
  end

  JET["Jetson Orin Nano (선택)"] -- "UDP 7708 (10Hz 보조 비전)" --> RV
  CM -- "UDP 7705 (1s / 연결 시 0.2s, rv_port 광고)" --> LAN["로컬망 (브로드캐스트)"]
  CN -- "UDP 7705 (1s, 전 IPv4 I/F)" --> LAN
  APP["휴대폰 내비 / 클라이언트"] -- "UDP 7706 (JSON)" --> CM
  AND["안드로이드 리얼리티뷰 앱"] <-- "UDP 7707 (구독 + 20Hz 유니캐스트 JSON/RVB1)" --> RV
  AND <-- "HTTP/SSE :7001 /api/reality_view/*" --> CW7001
  RV -- "/dev/shm/carrot_reality_view.json" --> CW7001
  APP -. "WS 7714 (지도→기기)" .-> CN
  VIEW["브라우저 / 태블릿 / Jetson"] <-- "WS :7000 /api/v1/drive/video" --> CW
  VIEW <-- "WS :7000 /ws/camera/road" --> CW
  VIEW -. "HTTP POST :5001/stream (비활성)" .-> WR
  VIEW -. "TCP :7711 / HTTP :8082 (비활성)" .-> XG
  AV -- "mDNS 5353 (.local / _ssh._tcp)" --> LAN
  CP -- "HTTP POST (10s, 외부 서버)" --> EXT["외부 cwp 서버"]
```

| 구분 | 포트 / 프로토콜 | 방향 | 상태 (실기기 기본) | 활성 조건 | 주요 소스 |
|---|---|---|---|---|---|
| `carrot_man` 상태 요약 | `UDP 7705` | 기기 → LAN (브로드캐스트/유니캐스트) | **활성** | 상시 (`always_run`) | `openpilot/selfdrive/carrot/carrot_man.py` |
| `carrot_navi` 탐색 비콘 | `UDP 7705` | 기기 → 전 IPv4 I/F (브로드캐스트) | **활성** | 상시 (`--no-beacon` 미지정) | `openpilot/selfdrive/carrot/carrot_navi.py` |
| `carrot_man` 내비/제어 수신 | `UDP 7706` | 앱 → 기기 | **활성** | 상시 (`RV_SUBSCRIBE`도 겸용) | `openpilot/selfdrive/carrot/carrot_serv.py` |
| **리얼리티뷰 (UDP)** | `UDP 7707` | 양방향 (구독 시 20Hz 유니캐스트) | **활성 (대기 0%)** | 구독자 존재 시에만 `can`/`SubMaster` 오픈 | `openpilot/selfdrive/carrot/reality_view.py` |
| **리얼리티뷰 (Jetson 입력)** | `UDP 7708` | Jetson → 기기 (10Hz 보조 비전) | **활성 (선택)** | Jetson 연동 및 구독 수요 존재 시 | `tools/jetlink/reality_view_aux.py` |
| **리얼리티뷰 (HTTP/SSE)** | `HTTP 7001` | 온디맨드 Snapshot / SSE | **활성** | LAN 직결 또는 Tailscale Bearer 인증 | `openpilot/selfdrive/carrot/server/creep_fix_web.py` |
| **영상 경로 1**: Carrot Web | `TCP/WS 7000` | 온디맨드 양방향 (다중 시청자) | **활성** | `CarrotVisionEnabled=1` + native `carrot-web` | `webapp/crates/server/src/http/road.rs`, `feeds/road.rs` |
| **영상 경로 2**: Carrot WebRTC | `HTTP/WebRTC 5001` | 온디맨드 P2P (단일 소유자) | 비활성 | `CarrotVisionEnabled=1` **AND** `/dev/shm/carrot_web_native` 없음 | `openpilot/system/webrtc/carrot_webrtcd.py`, `carrot_session.py` |
| **영상 경로 3**: Xiaoge 비전/데이터 | `TCP 7711` / `HTTP 8082` | 온디맨드 서버 / 스냅샷 | 비활성 | `ShareData=1` (데이터는 Tesla CAN 전용) | `openpilot/selfdrive/carrot/xiaoge_data.py`, `xiaoge/v_asm_server.py` |

---

## 2. UDP `7705` 브로드캐스트 (상시 송신) 및 `7706` 연동

두 프로세스(`carrot_man`, `carrot_navi`)가 **동일한 `UDP 7705` 포트**로 서로 다른 JSON 포맷을 1초 주기로 송신합니다. 수신 측은 **`navi_debug` 필드 값(`0` vs `1`)** 으로 두 패킷을 구분해야 합니다.

### 2.1 `carrot_man.py` — 기기 상태·주행 요약 (`navi_debug: 0`)

- **소스**: `openpilot/selfdrive/carrot/carrot_man.py` (`broadcast_version_info()`, `make_send_message()`)
- **소켓 설정**: `AF_INET`, `SOCK_DGRAM`, `SO_BROADCAST = 1`, 대상 포트 `7705`
- **전송 주기**:
  - 피어(`UDP 7706`) 미연결: `BROADCAST_INTERVAL = 1.0s` (서브넷 브로드캐스트 주소로 전송)
  - 피어 연결됨(`self.remote_addr != None`): `BROADCAST_REMOTE_INTERVAL = 0.2s` (해당 피어 IP로 **유니캐스트** 전환)
  - 네트워크 오류(`ENETUNREACH`, `EHOSTUNREACH`, `ENETDOWN`): `5.0s` 간격 재시도, 로그는 `30.0s` 간격 제한, `NetworkAddress`를 `"0.0.0.0"`으로 갱신
- **대상 브로드캐스트 주소 계산 (`get_broadcast_address()`)**:
  1. `8.8.8.8:80` UDP `connect()`로 기본 라우팅 로컬 IP 탐색
  2. `psutil.net_if_addrs()`에서 `127.*` 제외 IPv4 목록을 정렬(기본 라우팅 IP 우선)
  3. `addr.broadcast`가 있으면 사용, 없으면 `address/netmask`로 계산, 실패 시 `"255.255.255.255"`
- **송신 JSON 필드 명세**:

| 필드 | 타입 | 출처 | Offroad 시 값 | 설명 |
|---|---|---|---|---|
| `Carrot2` | `str \| null` | `Params("Version")` | 버전 문자열 | openpilot/Carrot 버전 |
| `IsOnroad` | `bool` | `Params("IsOnroad")` | `false` | 주행 중 여부 |
| `CarrotRouteActive` | `bool` | `self.navi_points_active` | `false` | 내비 경로 활성화 여부 |
| `ip` | `str` | `socket.gethostbyname(socket.gethostname())` (비PC) | IP 문자열 | 기기 IP (**아래 버그 참고**) |
| `port` | `int` | `self.carrot_man_port` | `7706` | 기기 UDP 수신 포트 |
| `navi_debug` | `int` | 상수 | `0` | `carrot_man` 패킷 식별자 (`1`=내비 비콘, `2`=리얼리티뷰 JSON 프레임) |
| `navi_http_port` | `int` | `NAVI_HTTP_PORT` | `7713` | 내비 HTTP 수신 포트 |
| `rv_port` | `int` | `RV_UDP_PORT` | `7707` | 리얼리티뷰 UDP 구독·유니캐스트 포트 |
| `rv_http_port` | `int` | `RV_HTTP_PORT` | `7001` | 리얼리티뷰 HTTP Snapshot/SSE 포트 |
| `rv_ver` | `int` | `RV_VERSION` | `1` | 리얼리티뷰 스키마/RVB1 버전 |
| `log_carrot` | `str` | `carState.logCarrot` | `""` | Carrot 상태 로그 문자열 |
| `v_cruise_kph` | `float \| int` | `carState.vCruise` | `0` | 설정 크루즈 속도 (km/h) |
| `carcruiseSpeed` | `float \| int` | `cruiseState.speed * 3.6` | `0` | 차량 크루즈 속도 (km/h) |
| `v_ego_kph` | `int` | `int(carState.vEgoCluster * 3.6 + 0.5)` | `0` | 계기판 기준 차속 (km/h) |
| `tbt_dist` | `int \| float` | `carrot_serv.xDistToTurn` | `0` | 다음 회전 안내 잔여 거리 |
| `sdi_dist` | `int \| float` | `carrot_serv.xSpdDist` | `0` | 단속 구간 잔여 거리 |
| `active` | `bool` | `selfdriveState.active` | `false` | 주행 제어 활성화 여부 |
| `xState` | `int` | `longitudinalPlan.xState` | `0` | 종방향 제어 상태 |
| `trafficState` | `int` | `longitudinalPlan.trafficState` | `0` | 신호등/정차 상태 |
| `lamp_bits` | `int` (`uint16`) | `vehicle_telemetry.py` | `0` | 전조등·후미등·제동등·방향지시등 등 **14비트 등화 비트마스크** (아래 표) |
| `lamps` | `object` | `vehicle_telemetry.py` | 모두 `false`/`0` | 등화류 상세 불리언/스위치 객체 (`head_low`, `tail`, `brake` 등) |
| `vehicle` | `object` | `vehicle_telemetry.py` | 기본값 | 기어·조향·페달·오토홀드·EPB·BSM·도어·와이퍼·EV·TPMS 통합 객체 |

#### `lamp_bits` 14비트 비트마스크 (`uint16`, `UDP 7705` / `UDP 7707` / `RVB1` 공통)

| 비트 | 마스크 | 상수명 | 설명 |
|---:|---|---|---|
| `0` | `0x0001` | `LAMP_HEAD_LOW` | 전조등 하향등 (`CGW1.CF_Gway_HeadLampLow`) |
| `1` | `0x0002` | `LAMP_HEAD_HIGH` | 전조등 상향등 (`CGW1.CF_Gway_HeadLampHigh`) |
| `2` | `0x0004` | `LAMP_TAIL` | 후미등 / 미등 (`CGW2.CF_Gway_IntTailAct` / `ExtTailAct` / 전조등 연동) |
| `3` | `0x0008` | `LAMP_BRAKE` | 제동등 실점등 (`CarState.brakeLights` / `brakePressed` / `TCS13.BrakeLight` / Niro `0x4a9` `0x40` / CAN-FD `0x412`) |
| `4` | `0x0010` | `LAMP_LEFT_BLINKER` | 좌측 방향지시등 논리 활성 (점멸 소등 구간 포함) |
| `5` | `0x0020` | `LAMP_RIGHT_BLINKER` | 우측 방향지시등 논리 활성 (점멸 소등 구간 포함) |
| `6` | `0x0040` | `LAMP_LEFT_LIT` | 좌측 방향지시등 램프 **실시간 점멸 ON** |
| `7` | `0x0080` | `LAMP_RIGHT_LIT` | 우측 방향지시등 램프 **실시간 점멸 ON** |
| `8` | `0x0100` | `LAMP_HAZARD` | 비상등 (`CGW1.CF_Gway_HazardSw` 또는 좌/우 동시 점등) |
| `9` | `0x0200` | `LAMP_REVERSE` | 후진등 (`gear == "R"` 또는 Niro `0x4a9` `0x20`) |
| `10` | `0x0400` | `LAMP_FOG_FRONT` | 전방 안개등 (`CGW1.CF_Gway_Frt_Fog_Act`) |
| `11` | `0x0800` | `LAMP_FOG_REAR` | 후방 안개등 (`CGW2.CF_Gway_RearFogAct`) |
| `12` | `0x1000` | `LAMP_AUTO_SW` | 라이트 스위치 AUTO 위치 (`light_sw == 3`) |
| `13` | `0x2000` | `LAMP_AUTO_DARK` | 오토라이트 조도 센서 야간/터널 판정 (`CGW2.CF_Gway_AutoLightValue` / CAN-FD `0x41c`) |

#### `lamps` 및 `vehicle` 객체 필드 (`bus=0` CAN + `CarState` 융합)

- **원본 CAN 소스 (`car.capnp` / `card.py` 무수정, 순수 Python `vehicle_telemetry.py` 직접 디코드)**:
  - 클래식 현대/기아·Niro EV: `0x541 CGW1`, `0x553 CGW2`, `0x394 TCS13`, `0x490 EPB11`, `0x507 TCS15`, `0x50b EV_Info`, `0x593 TPMS11`, Niro EV 전용 `0x4a9`(실점등 제동등 `0x40`·후진등 `0x20`), `0x595`(HV V/A·kW), `0x5c1`(회생제동 단수)
  - CAN-FD 폴백 (`>8B` 프레임 감지 및 `0x541` 미수신 시): `0x3c1`, `0x411`, `0x412`, `0x413`, `0x41c`
  - **오프로드 안전**: `IsOnroad == false`일 때 lazy `can` 소켓을 닫고 캐시를 초기화하여 **CPU 부하 `0%`** 유지. `RealityViewServer`가 활성(`20 Hz`)일 때는 동일 `can` 드레인을 공유해 중복 파싱하지 않습니다.
- **`lamps`**: `head_low`, `head_high`, `tail`, `brake`, `reverse`, `left_blinker`, `right_blinker`, `left_lamp`, `right_lamp`, `hazard`, `fog_front`, `fog_rear`, `auto_dark` (`bool`), `light_sw` (`int`: `0=OFF, 1=미등, 2=전조등, 3=AUTO`)
  - *참고*: `left_blinker`/`right_blinker`는 켜져 있는 동안 계속 `true`(UI 아이콘용), `left_lamp`/`right_lamp`는 실제 깜빡이 점멸 주기에 맞춰 `true/false` 토글(3D 차량 램프 점멸용).
- **`vehicle`**:
  - 주행/제어: `gear` (`"U"|"P"|"R"|"N"|"D"|"S"|"L"|"B"`), `gear_step` (`int`), `v_ms`, `a_ms2`, `steer_deg`, `steer_pressed`, `steer_torque`, `steer_touched` (`bool|null`), `gas_pct` (`0..100`), `gas_pressed`, `brake_pct` (`0..100`), `brake_pressed`, `regen_braking`, `auto_hold`, `parking_brake`, `standstill`, `cruise_gap` (`0..4`), `road_limit_kph` (`int`)
  - 바디/안전: `bsm_left`, `bsm_right`, `door_open` (`bool`), `doors` (`{fl, fr, rl, rr, trunk, hood}`), `seatbelt_unlatched` (`bool`), `wiper` (`0=OFF, 1=INT/AUTO, 2=LOW, 3=HIGH, 4=MIST`)
  - EV/타이어: `ev` (`{soc_pct, hv_v, hv_a, hv_kw, regen_level, charging}` — 미수신 필드는 `null`), `tpms_psi` (`{fl, fr, rl, rr}` psi 또는 `null`; `255` 미측정 센티넬 필터링 완료)

> **참고**: `UDP 7705` 패킷은 `separators=(",", ":")` 압축 JSON으로 송신되어 전체 확장 필드를 포함해도 약 **`1,180 ~ 1,230 B`**(단일 UDP MTU `<= 1,400 B`) 이내로 유지됩니다.

> **참고**: `carrot_man` 패킷은 피어가 `UDP 7706`으로 10초 동안 아무것도 보내지 않으면(`TimeoutError`) `self.remote_addr = None`으로 초기화되어 다시 `1.0s` 브로드캐스트 모드로 돌아갑니다.

### 2.2 `carrot_navi.py` — 내비 수신기 탐색 비콘 (`navi_debug: 1`)

- **소스**: `openpilot/selfdrive/carrot/carrot_navi.py` (`discovery_targets()`, `CarrotNaviDiscoveryBeacon`)
- **활성 조건**: `openpilot/system/manager/process_config.py`에서 `always_run`으로 실행 (`--no-beacon` 인자 없음)
- **전송 주기**: `DISCOVERY_INTERVAL_S = 1.0s` (최소 `0.2s`)
- **대상 인터페이스**: `127.*`를 제외한 **모든 IPv4 인터페이스** 각각에 소켓을 `bind((source_ip, 0))` 후 해당 인터페이스의 브로드캐스트 주소(미지정 시 `255.255.255.255`)로 송신
- **송신 JSON 포맷 (40B 내외)**:

```json
{"ip": "192.168.1.124", "navi_debug": 1}
```

- **목적**: 내비 앱이 `ip`를 읽어 `ws://<ip>:7714/api/navi/ws/v2/control/{app_version}`에 접속하도록 유도하는 탐색 전용 비콘입니다. (세부 사항은 [carrot_navi_api.md](../openpilot/selfdrive/carrot/carrot_navi_api.md) 참고)

### 2.3 짝이 되는 수신 포트: UDP `7706` (`CarrotServ.update`)

- **소스**: `carrot_man.py` (`carrot_man_thread()`, 최대 `4096B`, 타임아웃 `10s`) → `carrot_serv.py` (`CarrotServ.update()`)
- **방향**: 앱/클라이언트 → 기기 (응답 송신 코드는 현재 주석 처리됨)
- **주요 수신 필드**:
  - **제어/메타**: `carrotIndex`, `carrotCmd`, `carrotArg` (예: `LANECHANGE`), `timezone`, `epochTime`
  - **목적지**: `goalPosX`, `goalPosY`, `szGoalName`
  - **도로/단속** (`nRoadLimitSpeed` 키 존재 시 파싱): `nRoadLimitSpeed`, `roadcate`, `nSdiType`, `nSdiSpeedLimit`, `nSdiSection`, `nSdiDist`, `nSdiBlockType`, `nSdiBlockSpeed`, `nSdiBlockDist`, `nSdiPlusType`, `nSdiPlusSpeedLimit`, `nSdiPlusDist`, `nSdiPlusBlockType`, `nSdiPlusBlockSpeed`, `nSdiPlusBlockDist`
  - **회전 안내(TBT)/경로**: `nTBTDist`, `nTBTTurnType`, `szTBTMainText`, `szNearDirName`, `szFarDirName`, `nTBTNextRoadWidth`, `nTBTDistNext`, `nTBTTurnTypeNext`, `szTBTMainTextNext` *(현재 코드는 `szTBTMainText` 키를 읽음)*, `nGoPosDist`, `nGoPosTime`, `szPosRoadName`
  - **내비 GPS**: `vpPosPointLat`, `vpPosPointLon`, `nPosAngle`, `nPosSpeed`
  - **휴대폰 GPS** (`latitude` 키 존재 시 파싱, `0 <= accuracy <= 30m`일 때 반영): `latitude`, `longitude`, `heading`, `accuracy`, `gps_speed`

### 2.4 실측 캡처 및 확인된 버그/특이점

실기기(`comma mici`, `wlan0=192.168.1.124`, `tailscale0=100.69.123.38`)에서 `UDP 7705`를 3초간 캡처한 실제 패킷:

```text
FROM=100.69.123.38 LEN=40  BODY={"ip": "100.69.123.38", "navi_debug": 1}
FROM=192.168.1.124 LEN=40  BODY={"ip": "192.168.1.124", "navi_debug": 1}
FROM=192.168.1.124 LEN=1180 BODY={"Carrot2":"0.11.1","IsOnroad":false,"CarrotRouteActive":false,"ip":"100.69.123.38","port":7706,"navi_debug":0,"navi_http_port":7713,"rv_port":7707,"rv_http_port":7001,"rv_ver":1,"log_carrot":"","v_cruise_kph":0,"carcruiseSpeed":0,"v_ego_kph":0,"tbt_dist":0,"sdi_dist":0,"active":false,"xState":0,"trafficState":0,"lamp_bits":0,"lamps":{"head_low":false,"head_high":false,"tail":false,"brake":false,"reverse":false,"left_blinker":false,"right_blinker":false,"left_lamp":false,"right_lamp":false,"hazard":false,"fog_front":false,"fog_rear":false,"light_sw":0,"auto_dark":false},"vehicle":{"gear":"U",...}}
```

확인된 특이점:
1. **`carrot_man.py`의 `ip` 필드 오표기**: `wlan0`(`192.168.1.124`)로 송신하면서 `socket.gethostbyname(socket.gethostname())`이 `tailscale0` 주소를 먼저 반환해 `ip`가 `100.69.123.38`로 실려 나갑니다. 로컬 클라이언트는 **JSON의 `ip` 대신 UDP 송신자 주소(`recvfrom`의 `addr[0]`)** 를 우선 신뢰하는 것이 안전합니다.
2. **`carrot_navi.py`의 전 인터페이스 송신**: `127.*`만 제외하므로 `tailscale0`, 그리고 셀룰러(`ppp0`)가 올라왔을 때도 매초 비콘을 시도할 수 있습니다.
3. **클러스터 앱 주의**: `openpilot/selfdrive/carrot/cluster/cluster_navi_source.py` 역시 `UDP 7705`를 사용하므로, 같은 네트워크에서 여러 송신자가 섞이지 않도록 `navi_debug` 값과 송신 IP를 함께 확인해야 합니다.

---

## 3. 온디맨드 실시간 영상 스트리밍 경로 3가지

### 3.1 경로 1: Carrot Web `:7000` WebSocket (현재 활성 · 권장)

native Rust 서버(`carrot-web`, 포트 `7000`)가 **단일 인코더를 공유**하며 **여러 시청자가 동시에 접속**할 수 있는 경로입니다. 아무도 연결하지 않으면 인코딩/송신이 멈추고, 연결이 끊어져도 개별 세션만 정리됩니다.

#### (A) `/api/v1/drive/video` — 20Hz fMP4 + 주행 수치 통합 스트림 (권장)

- **엔드포인트**: `ws://<device-ip>:7000/api/v1/drive/video`
- **소스**: `openpilot/selfdrive/carrot/webapp/crates/server/src/http/road.rs`, `src/road/window.rs`, `src/road/rate.rs`, `src/road/run.rs`, `crates/protocol/src/drive.rs`
- **전송 흐름 제어 (Keepalive & Slow-Client 보호)**:
  - **Text 메시지 (`RoadVideoEvent`)**: `{"status":"<상태>"}`
    - 상태 enum (`camelCase`): `disabled`, `offroad`, `onroad`(운전자 카메라 전용), `starting`, `noCamera`, `noEncoder`, `live`
    - 상태가 바뀔 때 또는 `BEAT = 500ms`마다 전송.
  - **클라이언트 응답(ACK) 필수**: 서버가 보낸 모든 메시지에 대해 클라이언트는 **빈 메시지**를 돌려보내야 합니다(`max_message_size=64`, `max_frame_size=64`).
  - 미응답(in-flight) 메시지는 최대 **`WINDOW = 8`** 개까지 허용하며, `LOST = 5s` 동안 응답이 없으면 연결을 종료합니다.
  - 시청자가 뒤처지면(`LATE = 8` 프레임 이상 초과) 영상 대신 최신 `values`만 보내고, 다음 키프레임에서 영상을 복구합니다(버퍼 상한 `128` 프레임 / `4 MiB`).
- **Binary 메시지 포맷 (모든 정수는 Little-Endian)**:

| kind (`byte[0]`) | 이름 | 정확한 바이트 레이아웃 | 설명 |
|---:|---|---|---|
| `1` | `FORMAT` | `[u8: 1][u8: mime_len][bytes: mime][bytes: init_mp4]` | 코덱 MIME 문자열과 fMP4 초기화 세그먼트(SPS/PPS 포함) |
| `2` | `SCENE` | `[u8: 2][u32_le: frame][u8: facts][u32_le: values_len][bytes: values][bytes: mp4_fragment]` | 프레임별 주행 수치 + fMP4 미디어 조각(`moof`+`mdat`) |
| `3` | `VALUES` | `[u8: 3][u32_le: frame][u8: facts][bytes: values]` | 카메라 없음/인코더 불가/느린 링크 시 수치 데이터만 전송 |

- `facts` 비트 플래그:
  - `0x01`: 키프레임(IDR)
  - `0x02`: 광각 카메라(wide)
- 타임라인: `frame` 번호는 카메라 재시작 전까지 단조 증가하며, 미디어 시각(초) = `frame / 20` (타임스케일 `TIMESCALE / 20`, 20 FPS 기준).
- **적응형 비트레이트 제어 (`road/rate.rs`)**:
  - 단일 인코더가 **가장 느린 활성 시청자의 응답 지연**을 기준으로 3단계 조절: **`600 kbps` / `1.5 Mbps` / `3.0 Mbps`** (기본 시작: `1.5 Mbps`).
  - 응답 지연 분류: `< 250ms`=`Fine`, `250~499ms`=`Busy`, `>= 500ms`=`Behind`.
  - 하향: `Behind`가 `1s` 지속(변경 후 정착 `2s` 경과) 시 즉시 1단계 하향.
  - 상향: `Fine`이 `10s` 지속 시 1단계 상향(시험 실패 시 대기 시간 2배 증가, 최대 `160s`).
- **동작 조건**: `CarrotVisionEnabled=1` 이고 주행 중(`obd_onroad`)일 때 `live` 전환. Offroad에서는 `{"status":"offroad"}`만 반복.

#### (B) `/ws/camera/road` — 레거시 원시 H.264 프레임 WebSocket

- **엔드포인트**: `ws://<device-ip>:7000/ws/camera/road`
- **소스**: `openpilot/selfdrive/carrot/webapp/crates/server/src/http/feeds.rs`, `src/feeds/road.rs`
- **패킷 포맷**: `[u32_be: meta_len][bytes: meta_json][bytes: header + encoded_h264]`
  - `meta_len`은 **Big-Endian** `u32` (주의: `/api/v1/drive/video`는 Little-Endian).
- **`meta_json` 필드 (camelCase)**:
  - `camera` (`"road"`), `codec` (SPS에서 추출, 기본 `"avc1.640028"`), `frameId`, `width`, `height`, `flags`, `encodeId`, `segmentId`, `frameType`, `timestampSof` (`null`), `timestampEof` (`null`), `keyFrame` (`bool`, `flags & 8` 또는 IDR NAL), `size` (`header.len + data.len`), `ts` (Unix 초 `float`).
- 두 인코더가 동시에 올 경우 기본 도로 카메라(`ROAD[0]`)를 우선 선택해 1초간 보조 스트림을 무시(디코더 충돌 방지).

#### (C) `/api/v1/system/driver-camera/video` — 오프로드 운전자 카메라 미리보기

- **엔드포인트**: `ws://<device-ip>:7000/api/v1/system/driver-camera/video`
- **소스**: `openpilot/selfdrive/carrot/webapp/crates/server/src/http/road.rs`, `src/road/run.rs`
- 포맷은 `/api/v1/drive/video`와 완전히 동일합니다.
- **안전 가드**: **시동 꺼짐(Offroad) 상태에서만** 시청자가 있는 동안 카메라를 활성화하며, 주행 Software가 필요로 하는 시동(Onroad) 진입 시 즉시 `{"status":"onroad"}` 상태로 전환하고 미리보기를 중단합니다.

---

### 3.2 경로 2: Carrot Vision WebRTC `:5001` (구형 웹 모드 · 현재 비활성)

- **소스**:
  - `openpilot/system/webrtc/carrot_webrtcd.py`
  - `openpilot/system/webrtc/carrot_session.py`
  - `openpilot/system/webrtc/webrtcd.py`
  - `openpilot/system/manager/process_config.py` (`enable_webrtc`)
- **활성 조건**:
  ```python
  params.get_bool("CarrotVisionEnabled") and not (CARROT_WEB_EXTERNAL and os.path.isdir("/dev/shm/carrot_web_native"))
  ```
  - 현재 실기기에서는 native `carrot-web`이 `/dev/shm/carrot_web_native`를 생성하므로 **`carrot_webrtcd`와 `carrot_vision_encoderd`가 모두 비활성** 상태입니다.
- **포트 / API** (활성화 시):
  - `POST http://<device-ip>:5001/stream` — WebRTC SDP Offer/Answer 교환
  - `POST /notify`, `GET /schema`, `OPTIONS /{tail:.*}` (CORS 허용)
- **요청 JSON (`CarrotStreamRequestBody`)**:
  - `sdp`, `cameras` (예: `["road"]`), `bridge_services_in`, `bridge_services_out`, `client_id`, `device_id`, `tab_id`, `attempt_id`, `takeover` (`bool`), `carrot_state` (`bool`)
- **응답 JSON**: `{"sdp": "<answer>", "type": "answer"}`
- **세션 소유권 / 충돌 정책**:
  - `road` 카메라를 요청하는 WebRTC 세션은 **단일 소유자** 모델입니다.
  - 다른 클라이언트가 이미 `road`를 점유 중이고 `takeover: false`이면 `HTTP 409 Conflict`와 `{"ok": false, "code": "carrot_vision_busy", ...}` 반환.
  - `takeover: true`이면 기존 세션을 종료하고 교체.
  - 세션 활성 상태는 `CarrotVisionActive` param에 반영되어 `carrot_vision_encoderd`(`./encoderd --carrot-vision-road`)를 깨우거나 유휴 상태로 되돌립니다.
  - 코어 친화도: `CARROT_VISION_WEBRTC_CORES` (기본 `0,1,2`).

---

### 3.3 경로 3: Xiaoge 데이터/비전 서버 (`TCP 7711` + `HTTP 8082`, 현재 비활성)

- **소스**: `openpilot/selfdrive/carrot/xiaoge_data.py`, `openpilot/selfdrive/carrot/xiaoge/v_asm_server.py`
- **활성 조건**: `Params("ShareData") == 1` (`enable_xiaoge_data`). 현재 실기기는 `ShareData=0`으로 비활성.
- **구성 요소 1: `TCP 7711` 데이터 브로드캐스터 (20Hz)**
  - 프레이밍: `[u32_be: payload_len][bytes: json]`
  - 클라이언트 요청: 4바이트 Big-Endian `2` 전송 시 4바이트 `0` 응답(ping).
  - 데이터 내용: **Tesla 전용** CAN(`tesla_modely_hw4_perception`, bus `2`, `0x25D`/`605` `APP_trafficControl`)에서 추출한 신호등/정지선 거리:
    ```json
    {
      "version": 1,
      "sequence": 0,
      "timestamp": 12345.67,
      "ip": "192.168.1.124",
      "data": {
        "carState": {
          "stopLineDist": 24.5,
          "trafficLightColor": 1
        }
      }
    }
    ```
  - 타 제조사 차량(예: 현대/기아)에서는 `is_tesla == False`이므로 패킷을 보내지 않습니다.
- **구성 요소 2: `HTTP 8082` 비전 스냅샷 서버 (`v_asm_server.py`)**
  - `GET /`: 웹 UI HTML
  - `GET /api/status`: 서비스 상태 JSON
  - `GET /api/config`, `POST /api/config`, `DELETE /api/config`: 설정 조회/저장/삭제
  - `POST /api/settings`: 런타임 설정 변경
  - `GET /api/snapshot?stream=wide|road`: 현재 카메라 프레임 **JPEG 스냅샷** (`image/jpeg`, `Cache-Control: no-store`). 프레임이 없으면 `503`.
  - Carrot Web에서 `/xiaoge/api/snapshot?stream=road|wide`로 프록시됩니다.

---

## 4. 리얼리티뷰(Reality View) 실시간 3D 씬 스트리밍 명세 (`UDP 7707` / `7708` / `:7001`)

테슬라 리얼리티뷰와 동일하게 **콤마·Jetson은 센서 융합 및 3D 좌표 벡터만 송출하고, 안드로이드 디바이스 GPU가 `60~120 fps`로 보간 렌더링**하는 분리형 아키텍처입니다.

- **주요 소스**:
  - 콤마 융합/송출 서버: `openpilot/selfdrive/carrot/reality_view.py`, `openpilot/selfdrive/carrot/carrot_man.py`
  - HTTP Snapshot / SSE 게이트웨이: `openpilot/selfdrive/carrot/server/creep_fix_web.py` (`:7001`)
  - Jetson 보조 비전 피더(선택): `tools/jetlink/reality_view_aux.py`, `tools/jetlink/admin/admin_server.py`

### 4.1 아키텍처 개요 (콤마 단독 vs `+ Jetson` · 미구독 시 부하 0)

| 항목 | 콤마 단독 (`jetson: 0`) | `+ Jetson` 확장 (`jetson: 1`) |
| :--- | :--- | :--- |
| **객체 위치·속도** | 만도 레이더 `liveTracks`(32슬롯) + 순정 카메라 `bus=1 0x238~0x24f`(8슬롯) 융합 + NMS 중복 제거 | 기존 융합 결과에 광각 카메라(`wideRoadCam`) 근거리 사각지대 객체 병합 (`src: "J"`) |
| **차종·보행자 분류** | 순정 카메라 `m0[6] & 0x0f` (`승용/SUV/버스/오토바이/보행자/자전거`, 협각 최대 8개) | 개수 제한 없이 전방 광각 전체 분류 (`트럭/라바콘·볼라드` 포함) |
| **차량 전면 방향 (`yaw`)** | 움직이는 차량(선행·차선변경·주행 대향차 `180°`) = 차선 접선각 + 횡속도 벡터 | 정지 차량(교차로 `±90°` 대기·맞은편 정차 `180°`) 외형 기반 `yaw` 우선 적용 |
| **바닥 화살표·신호등·정지선** | `carrotNavi` (`laneCurrent`/`laneAhead` `turnInfo[]`, `trafficSignal`)를 `modelV2` 차선에 투영 (`src: "N"`) | Jetson 노면 페인트 IPM 역투영·신호등 인식이 있으면 우선 대체 (`src: "J"`) |
| **평균 패킷 / 대역폭 (`20Hz`)** | `RVB1` 약 **`210 ~ 280 B`** (`~5 KB/s`), JSON 약 `650 ~ 1,100 B` (`~18 KB/s`) | `RVB1` 약 **`280 ~ 420 B`** (`~7 KB/s`), JSON 단일 MTU `<= 1,400 B` 상한 보장 |

> **부팅·자원 안전 설계**:
> - `RealityViewServer`는 이미 리틀 코어(`[0, 1, 2]`)에서 동작 중인 `carrot_man.py` 내부 데몬 스레드로 실행되므로 **콜드부팅 시간 증가가 `0초`**입니다.
> - 활성 구독자(UDP `7707` 리스 또는 `:7001` SSE 수요)가 **`0`명**이면 `can`(`100Hz`) 및 `SubMaster` 소켓을 닫고 `select(timeout=0.25)` 상태로 대기하므로 **CPU 점유율 `0%`, 무선 트래픽 `0 B/s`**입니다.
> - Wi-Fi 브로드캐스트 병목을 피하기 위해 **탐색만 기존 `UDP 7705`**, **실제 `20 Hz` 씬 데이터는 요청 클라이언트 IP로만 유니캐스트(Unicast)** 전송합니다.

### 4.2 통일 3D 좌표계 및 코드표 (객체 클래스·노면 화살표·신호등)

**좌표계 원점**: 자차 전면 범퍼 중앙 지면 `(0, 0, 0)` (자차 차체는 `x ∈ [-4.55, 0.0]`, `y ∈ [-0.91, +0.91]`)

| 축 / 값 | 방향 및 단위 | 비고 |
| :--- | :--- | :--- |
| **`+X`** | 전방 (`m`) | `modelV2`는 카메라 기준이므로 `-1.1m`, `0x238`은 `-0.9m` 보정 완료 |
| **`+Y` / `-Y`** | **`+Y` = 우측 (`m`)**, `-Y` = 좌측 (`m`) | `liveTracks`/`radarState` ISO `+yRel`(좌측)은 서버에서 부호 반전(`y = -yRel`) 완료 |
| **`+Z`** | 상방 지면 높이 (`m`) | 도로 노면 데칼은 `z = 0.015 ~ 0.03` 권장 |
| **`yaw`** | 라디안 (`-π ~ +π`) | `0`=전방 동일방향, **`+π/2`=우향**(좌측 교차도로 대기), **`-π/2`=좌향**(우측 교차도로 대기), **`±π`=대향차** |

**차선 X 격자 (`X_GRID`, 10포인트 고정)**: `[0, 4, 8, 12, 18, 25, 33, 42, 52, 65]` (m)

**객체 클래스 코드 (`cls`)**:

| 코드 | 이름 | 기본 치수 `(L × W)` | 출처 매핑 |
|---:|---|---|---|
| `0` | `unknown` | `4.45 × 1.86 m` | 미분류 (보통 `1`로 정규화) |
| `1` | `car` (승용차) | `4.45 × 1.86 m` | `0x238: 0x1`, 레이더 단독 기본값 |
| `2` | `bus` (버스/대형) | `9.20 × 2.42 m` | `0x238: 0x2` |
| `3` | `moto` (오토바이) | `1.90 × 0.72 m` | `0x238: 0x3` |
| `4` | `truck` (화물트럭) | `6.80 × 2.28 m` | Jetson 비전 |
| `5` | `ped` (보행자) | `0.55 × 0.55 m` | `0x238: 0x5` |
| `6` | `bike` (자전거) | `1.90 × 0.72 m` | `0x238: 0x6` |
| `7` | `suv` (SUV/RV) | `4.55 × 2.02 m` | `0x238: 0x1` 중 `w_avg >= 1.98m` 또는 Jetson |
| `8` | `cone` (라바콘/규제봉) | `0.45 × 0.45 m` | Jetson 비전 |

**노면 화살표 코드 (`t`)**: `0=none`, `1=직진(↑)`, `2=좌회전(↰)`, `3=우회전(↱)`, `4=직진+좌회전(↑↰)`, `5=직진+우회전(↑↱)`, `6=유턴(↶)`, `7=좌회전+유턴(↰↶)`, `8=횡단보도 예고 마름모(◇)`

**신호등 상태 코드 (`st`)**: `0=unknown`, `1=적색`, `2=황색`, `3=녹색`, `4=좌회전 녹색`, `5=직진+좌회전 녹색`

**센서 출처 코드 (`src`)**: `R`(0)=레이더 단독, `C`(1)=순정 카메라(`0x238`) 단독, `F`(2)=카메라+레이더 융합, `J`(3)=Jetson 광각 비전 보강, `N`(4)=`carrotNavi` 투영

### 4.3 탐색 → 구독/Keepalive → 해제 프로토콜 (`UDP 7707` / `7706`)

1. **탐색**: 안드로이드 앱이 `UDP 7705`에서 `navi_debug: 0` 패킷 수신 시 **`recvfrom`의 송신 IP(`sender_ip`)**와 `rv_port`(`7707`), `rv_http_port`(`7001`), `rv_ver`(`1`)를 확인합니다. *(참고: `ip` 필드에는 `tailscale0` 주소가 들어갈 수 있으므로 `sender_ip` 우선 사용)*
2. **구독 및 Keepalive (2~3초마다 재전송, 서버 TTL `10.0초`)**: `<sender_ip>:7707` (또는 호환용 `UDP 7706`)으로 아래 JSON 송신:
   ```json
   {"cmd": "subscribe", "format": "rvb1", "hz": 20, "reply_port": 0}
   ```
   - `format`: `"rvb1"`(권장, 초경량 바이너리) 또는 `"json"`(디버깅용)
   - `hz`: `1..20` (기본 `20`)
   - `reply_port`: `0`(요청을 보낸 에페메럴 포트로 수신 — 권장), `7705`(기존 `7705` 소켓에서 `navi_debug: 2`로 함께 수신), 또는 `1024..65535`
   - 서버 응답 (`reality_view_ack`):
     ```json
     {"ok":true,"type":"reality_view_ack","status":"subscribed","ver":1,"format":"rvb1","hz":20,"dest_port":54321,"ttl_s":10.0}
     ```
   - 보안 제한: 최대 구독자 `8`명. 브로드캐스트(`255.255.255.255`, `*.255`), 멀티캐스트, 공인 IP, 통신사 `10.0.0.0/8`은 거부(`127.0.0.0/8`, `192.168.0.0/16`, `172.16.0.0/12`, `100.64.0.0/10`만 허용).
3. **상태 확인 / 해제**:
   - Ping: `{"cmd": "ping"}` → `{"ok":true,"type":"reality_view_ack","status":"pong","ver":1,"active":true,"subscribers":1,"jetson":false}`
   - 해제(앱 백그라운드/종료 시 권장): `{"cmd": "unsubscribe", "reply_port": 0}`

### 4.4 JSON 포맷 (`format: "json"`, `navi_debug: 2`)

```json
{
  "navi_debug": 2,
  "type": "reality_view",
  "ver": 1,
  "seq": 142,
  "ts": 1234.567,
  "jetson": 1,
  "ego": {
    "v": 42.3, "vc": 60, "st": -1.2, "brk": 0, "act": 1, "lim": 60,
    "lamps": 12293, "lsw": 3, "g": "D", "gap": 3, "hold": 0, "epb": 0,
    "bsm": 0, "door": 0, "belt": 0, "wip": 0, "gas": 18, "gp": 1, "bp": 0,
    "rb": 0, "sp": 0, "ss": 0, "chg": 0, "a": 0.42, "soc": 95.0, "kw": 12.4,
    "rgn": 3, "tpms": [40.0, 39.0, 40.0, 35.0]
  },
  "road": {
    "l": [[-5.0,-5.0,-4.9,-4.8,-4.7,-4.6,-4.4,-4.2,-4.0,-3.8], [-1.7,-1.7,-1.6,-1.6,-1.5,-1.4,-1.3,-1.2,-1.1,-1.0], [1.7,1.7,1.7,1.8,1.8,1.9,2.0,2.1,2.2,2.3], [5.0,5.0,5.0,5.1,5.1,5.2,5.3,5.4,5.5,5.6]],
    "lp": [0.42, 0.91, 0.89, 0.35],
    "e": [[-8.2,-8.2,-8.1,-8.0,-7.9,-7.8,-7.6,-7.4,-7.2,-7.0], [6.8,6.8,6.8,6.9,6.9,7.0,7.1,7.2,7.3,7.4]],
    "p": [0.0, 0.0, 0.02, 0.05, 0.09, 0.14, 0.21, 0.28, 0.36, 0.45]
  },
  "o": [
    {"id": 12, "cls": 1, "x": 14.8, "y": 0.12, "yaw": 0.02, "v": 11.4, "w": 1.86, "l": 4.45, "brk": 0, "lead": 1, "src": "F"},
    {"id": 45, "cls": 2, "x": 28.4, "y": -8.9, "yaw": 3.12, "v": -10.8, "w": 2.42, "l": 9.20, "brk": 0, "lead": 0, "src": "J"}
  ],
  "ar": [{"x": 18.0, "y": 0.0, "t": 1, "rec": 1, "yaw": 0.02, "src": "N"}],
  "sg": [{"x": 38.0, "y": 7.7, "st": 3, "rem": 12, "src": "N"}],
  "sl": [32.0]
}
```

- 단일 UDP MTU(`1,400 B`) 초과 시 서버가 `ar` 후반 → 가장 먼 비-선행 객체(`lead == 0`) 순으로 자동 축소해 단편화를 방지합니다.
- `ego`:
  - 기본: `v`(km/h), `vc`(SCC 설정 km/h), `st`(조향각 deg), `brk`(제동등 실점등 0/1), `act`(제어 활성 0/1), `lim`(도로 제한속도 km/h, 없으면 0).
  - 확장(`vehicle_telemetry.py`): `lamps`(`uint16` `lamp_bits`, 2.1절 표 동일), `lsw`(`0..3`), `g`(`"U"|"P"|"R"|"N"|"D"|"S"|"L"|"B"`), `gap`(`0..4`), `hold`/`epb`/`belt`/`gp`/`bp`/`rb`/`sp`/`ss`/`chg`(`0/1`), `bsm`(`bit0=L, bit1=R`), `door`(`bits0..5=FL,FR,RL,RR,trunk,hood, bit6=any`), `wip`(`0..4`), `gas`(`0..100%`), `a`(종가속도 m/s²), `soc`(배터리 %, `null` 가능), `kw`(HV 전력 kW, 회생은 음수, `null` 가능), `rgn`(회생단수 `0..4`), `tpms`(`[fl,fr,rl,rr]` psi 또는 `null`).
- `o[]`: `id`(추적 ID), `cls`, `x`/`y`(m), `yaw`(rad), `v`(지면 속도 m/s, 음수=대향), `w`/`l`(m), `brk`, `lead`, `src`.

### 4.5 `RVB1` 바이너리 포맷 (`format: "rvb1"`, 권장 · Little-Endian)

안드로이드 앱 프로덕션 연동 시 파싱 비용·대역폭 최소화를 위해 **`RVB1` 바이너리 포맷**을 권장합니다. (Python 기준 `struct.Struct("<4sBBHIdBBBBHHf")` 등)

**① 헤더 (`32 Bytes`, 오프셋 `0..31`)**

| 오프셋 | 크기 | 타입 | 필드 | 설명 |
|---:|---:|---|---|---|
| `0` | `4` | ASCII | `magic` | 고정 `"RVB1"` (`0x52 0x56 0x42 0x31`) |
| `4` | `1` | `uint8` | `ver` | `1` |
| `5` | `1` | `uint8` | `flags` | `bit0`=Jetson 활성, `bit1`=제어 활성(`act`), `bit2`=자차 제동등 실점등(`brk`), **`bit3` (`0x08`)=`EGO_EXT` 16B 후미 블록 포함** |
| `6` | `2` | `uint16` | `v_kph_x10` | 자차 속도 (`÷ 10.0` km/h) |
| `8` | `4` | `uint32` | `seq` | 단조 증가 프레임 번호 |
| `12` | `8` | `float64` | `ts_s` | 송신 기기 단조 시각 (초) |
| `20` | `1` | `uint8` | `n_obj` | 객체 개수 (`0..24`) |
| `21` | `1` | `uint8` | `n_arr` | 노면 화살표 개수 (`0..20`) |
| `22` | `1` | `uint8` | `n_sig` | 신호등 개수 (`0..6`) |
| `23` | `1` | `uint8` | `n_stop` | 정지선 개수 (`0..4`) |
| `24` | `2` | `uint16` | `vc_kph` | 크루즈 설정 속도 (km/h) |
| `26` | `2` | `uint16` | `lim_kph` | 도로 제한속도 (km/h, `0`=미상) |
| `28` | `4` | `float32` | `steer_deg` | 조향각 (deg) |

**② 도로 기하 블록 (`144 Bytes`, 오프셋 `32..175`)**: `struct "<70h4B"`
- `int16[10] × 4`: `l[0..3]` 차선 Y좌표 (`÷ 100.0` m)
- `int16[10] × 2`: `e[0..1]` 좌·우 도로 경계 Y좌표 (`÷ 100.0` m)
- `int16[10]`: `p` 주행 계획 궤적 Y좌표 (`÷ 100.0` m)
- `uint8[4]`: `lp[0..3]` 차선 신뢰도 (`÷ 255.0`)

**③ 가변 배열 블록 (헤더 순서대로 연속 배치)**
- **객체 (`n_obj × 16 B`, `<HBBhhhHBBbB`)**: `id(u16)`, `cls(u8)`, `flags(u8: bit0=brk, bit1=lead, bits2..4=src_code)`, `x_cm(i16 ÷100)`, `y_cm(i16 ÷100)`, `yaw_mrad(i16 ÷1000)`, `w_cm(u16 ÷100)`, `l_dm(u8 ÷10)`, `reserved(u8)`, `v_half(i8 ÷2.0 m/s, -63.5..+63.5)`, `reserved(u8)`
- **노면 화살표 (`n_arr × 8 B`, `<hhBBh`)**: `x_cm(i16 ÷100)`, `y_cm(i16 ÷100)`, `kind(u8)`, `rec(u8: 0/1 추천차로)`, `yaw_mrad(i16 ÷1000)`
- **신호등 (`n_sig × 8 B`, `<hhBBBB`)**: `x_cm(i16 ÷100)`, `y_cm(i16 ÷100)`, `state(u8)`, `remain_s(u8)`, `src_code(u8)`, `reserved(u8)`
- **정지선 (`n_stop × 2 B`, `<h`)**: `x_cm(i16 ÷100)`

**④ 자차 확장 상태 블록 (`RVB1_EGO_EXT`, `16 Bytes`, `<HBBBBBBhhBBBB`, `flags & 0x08` 시 후미 부착)**

> 기존 구버전 클라이언트(헤더 `flags & 0x08 == 0` 가정)와 하위 호환되도록 **정지선 블록 뒤**에 선택적으로 부착됩니다.

| 블록 내 오프셋 | 크기 | 타입 | 필드 | 설명 |
|---:|---:|---|---|---|
| `0` | `2` | `uint16` | `lamp_bits` | 2.1절과 동일한 14비트 등화 비트마스크 (`0x0001 ~ 0x2000`) |
| `2` | `1` | `uint8` | `gear_code` | `0=U`, `1=P`, `2=R`, `3=N`, `4=D`, `5=S`, `6=L`, `7=B` |
| `3` | `1` | `uint8` | `light_wiper` | `bits0..1=light_sw(0..3)`, `bits2..4=wiper(0..4)`, `bit5=steer_pressed`, `bit6=standstill`, `bit7=charging` |
| `4` | `1` | `uint8` | `chassis_flags` | `bit0=auto_hold`, `bit1=epb`, `bit2=bsm_l`, `bit3=bsm_r`, `bit4=belt_unlatched`, `bit5=gas_pressed`, `bit6=brake_pressed`, `bit7=regen_braking` |
| `5` | `1` | `uint8` | `door_mask` | `bit0=FL`, `bit1=FR`, `bit2=RL`, `bit3=RR`, `bit4=trunk`, `bit5=hood`, `bit6=any_door_open` |
| `6` | `1` | `uint8` | `cruise_regen` | `bits0..2=cruise_gap(0..4)`, `bits3..5=regen_level(0..4)` |
| `7` | `1` | `uint8` | `soc_x2` | 배터리 SOC (`÷ 2.0` %, `0..200`), **`255`=미상(`null`)** |
| `8` | `2` | `int16` | `a_cms2` | 종가속도 (`÷ 100.0` m/s²) |
| `10` | `2` | `int16` | `kw_x10` | HV 전력 (`÷ 10.0` kW, 회생은 음수), **`-32768`=미상(`null`)** |
| `12..15` | `4` | `uint8[4]` | `tpms_fl,fr,rl,rr` | 타이어 공기압 (psi), **`0`=미상(`null`)** |

### 4.6 HTTP Snapshot / SSE 경로 (`:7001`, LAN · Tailscale 공용)

UDP 브로드캐스트가 통과하지 않는 **Tailscale 원격 접속** 또는 디버깅 환경에서는 `:7001` HTTP 엔드포인트를 그대로 사용할 수 있습니다(기존 `:7001` LAN 바이패스 및 Tailscale Bearer 인증 정책 적용).

| 엔드포인트 | 응답 | 설명 |
| :--- | :--- | :--- |
| `GET :7001/api/reality_view/snapshot?wake=1` | `application/json` | `?wake=1` 지정 시 서버를 깨워 최신 1프레임(`{"ok":true,"ver":1,"rv_port":7707,"scene":{...}}`) 반환 |
| `GET :7001/api/reality_view/stream?hz=20` | `text/event-stream` | `hz`(`1..20`) 주기로 `data: <scene_json>\n\n` 연속 스트리밍. 연결 종료 시 수요 자동 해제 |

> 안드로이드 앱 권장 전환 정책: **내부망(LAN) 감지 시 `UDP 7707 (RVB1)`**, **내부망 이탈(Tailscale) 시 `:7001/api/reality_view/stream` (SSE)**으로 자동 전환.

### 4.7 Jetson 보조 비전 피더 규격 (`UDP 7708`) 및 빅모델 보호 정책

`Light speed 2` 빅모델(`GPU ~24.2ms`, `50ms` 주기 중 약 `52%` 유휴)과 단일 GPU를 공유하므로, `tools/jetlink/reality_view_aux.py`는 다음 안전 가드를 강제합니다.

- **수요 연동**: `1Hz`로 `{"type":"jetson_rv_ping"}` 전송 → 콤마 응답 `{"type":"jetson_rv_demand","active":true|false,"target_hz":10|0}`. 안드로이드 구독자가 없으면 **`0 Hz`** 유지.
- **저우선순위 & 온도 히스테리시스**: `os.nice(10)` 구동, `<75°C: 10Hz` / `75~82°C: 5Hz` / `>=82°C: 일시정지(0Hz)` (`<78°C` 복귀). 추론 시간이 `14ms`를 3연속 초과해도 자동 `5Hz` 감속. *(쿨링팬 설정 및 `/opt/carrot-jetlink/current` 미수정)*
- **송신 페이로드 (`UDP 7708`, 10Hz)**:
  ```json
  {
    "type": "jetson_rv_aux", "ver": 1, "ts": 1234.5, "hz": 10, "temp_c": 64.2, "infer_ms": 5.1,
    "o": [{"x": 18.2, "y": -10.5, "cls": 1, "yaw": 1.571, "v": 0.0, "w": 1.88, "l": 4.5, "brk": 1}],
    "ar": [{"x": 20.0, "y": 0.0, "t": 1, "rec": 1, "yaw": 0.0}],
    "sg": [{"x": 38.0, "y": 7.5, "st": 1, "rem": 15}],
    "sl": [32.0]
  }
  ```
- 콤마 서버는 `450ms` 동안 새 `jetson_rv_aux`가 없으면 자동으로 `jetson: 0`(콤마 단독 모드)으로 폴백하며, `:7011` Jetson 관리 페이지 상태 API에 `reality_view_aux` 상태가 함께 노출됩니다.

### 4.8 안드로이드(Kotlin) 최소 연동 예제 및 `60~120fps` 보간 팁

```kotlin
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.nio.ByteBuffer
import java.nio.ByteOrder

data class RvObject(
  val id: Int, val cls: Int, val x: Float, val y: Float, val yaw: Float,
  val v: Float, val w: Float, val l: Float, val brk: Boolean, val lead: Boolean, val src: Int
)

data class RvEgoExt(
  val lampBits: Int, val gearCode: Int, val lightSw: Int, val wiper: Int,
  val autoHold: Boolean, val epb: Boolean, val bsmLeft: Boolean, val bsmRight: Boolean,
  val doorMask: Int, val beltUnlatched: Boolean, val cruiseGap: Int, val regenLevel: Int,
  val socPct: Float?, val accelMs2: Float, val hvKw: Float?, val tpmsPsi: List<Int?>
)

data class RvFrame(val seq: Long, val flags: Int, val egoExt: RvEgoExt?, val objs: List<RvObject>)

fun decodeRvb1(data: ByteArray, length: Int): RvFrame? {
  if (length < 176) return null
  val bb = ByteBuffer.wrap(data, 0, length).order(ByteOrder.LITTLE_ENDIAN)
  if (bb.get() != 'R'.code.toByte() || bb.get() != 'V'.code.toByte() ||
      bb.get() != 'B'.code.toByte() || bb.get() != '1'.code.toByte()) return null
  val ver = bb.get().toInt() and 0xFF
  val flags = bb.get().toInt() and 0xFF
  val vKph = (bb.short.toInt() and 0xFFFF) / 10f
  val seq = bb.int.toLong() and 0xFFFFFFFFL
  val ts = bb.double
  val nObj = bb.get().toInt() and 0xFF
  val nArr = bb.get().toInt() and 0xFF
  val nSig = bb.get().toInt() and 0xFF
  val nStop = bb.get().toInt() and 0xFF
  val vcKph = bb.short.toInt() and 0xFFFF
  val limKph = bb.short.toInt() and 0xFFFF
  val steerDeg = bb.float

  // Skip or read 144B road geometry block: l[0..3](40*i16), e[0..1](20*i16), p(10*i16), lp(4*u8)
  bb.position(bb.position() + 144)

  val objs = ArrayList<RvObject>(nObj)
  repeat(nObj) {
    val id = bb.short.toInt() and 0xFFFF
    val cls = bb.get().toInt() and 0xFF
    val oFlags = bb.get().toInt() and 0xFF
    val x = bb.short / 100f
    val y = bb.short / 100f
    val yaw = bb.short / 1000f
    val w = (bb.short.toInt() and 0xFFFF) / 100f
    val l = (bb.get().toInt() and 0xFF) / 10f
    bb.get() // reserved
    val v = bb.get() / 2f
    bb.get() // reserved
    objs += RvObject(
      id, cls, x, y, yaw, v, w, l,
      brk = (oFlags and 1) != 0,
      lead = (oFlags and 2) != 0,
      src = (oFlags shr 2) and 0x07
    )
  }

  // Skip arrows (8B), signals (8B), stoplines (2B) to reach optional 16B EGO_EXT trailer
  val tailSkip = nArr * 8 + nSig * 8 + nStop * 2
  var egoExt: RvEgoExt? = null
  if ((flags and 0x08) != 0 && bb.remaining() >= tailSkip + 16) {
    bb.position(bb.position() + tailSkip)
    val lampBits = bb.short.toInt() and 0xFFFF
    val gearCode = bb.get().toInt() and 0xFF
    val lightWiper = bb.get().toInt() and 0xFF
    val chassis = bb.get().toInt() and 0xFF
    val doorMask = bb.get().toInt() and 0x7F
    val cruiseRegen = bb.get().toInt() and 0xFF
    val socRaw = bb.get().toInt() and 0xFF
    val accelMs2 = bb.short / 100f
    val kwRaw = bb.short.toInt()
    val tpms = List(4) { val p = bb.get().toInt() and 0xFF; if (p > 0) p else null }
    egoExt = RvEgoExt(
      lampBits = lampBits, gearCode = gearCode,
      lightSw = lightWiper and 0x03, wiper = (lightWiper shr 2) and 0x07,
      autoHold = (chassis and 0x01) != 0, epb = (chassis and 0x02) != 0,
      bsmLeft = (chassis and 0x04) != 0, bsmRight = (chassis and 0x08) != 0,
      doorMask = doorMask, beltUnlatched = (chassis and 0x10) != 0,
      cruiseGap = cruiseRegen and 0x07, regenLevel = (cruiseRegen shr 3) and 0x07,
      socPct = if (socRaw == 255) null else socRaw / 2f,
      accelMs2 = accelMs2,
      hvKw = if (kwRaw == -32768) null else kwRaw / 10f,
      tpmsPsi = tpms
    )
  }
  return RvFrame(seq, flags, egoExt, objs)
}

// 구독 및 2.5초 Keepalive 예시 (백그라운드 IO 스레드에서 실행)
fun runRvSubscriber(commaIp: String, onPacket: (ByteArray, Int) -> Unit) {
  DatagramSocket().use { sock ->
    sock.soTimeout = 500
    val dest = InetAddress.getByName(commaIp)
    val subMsg = """{"cmd":"subscribe","format":"rvb1","hz":20,"reply_port":0}""".toByteArray()
    val buf = ByteArray(1500)
    var nextPing = 0L
    try {
      while (!Thread.currentThread().isInterrupted) {
        val now = System.currentTimeMillis()
        if (now >= nextPing) {
          sock.send(DatagramPacket(subMsg, subMsg.size, dest, 7707))
          nextPing = now + 2500L
        }
        try {
          val pkt = DatagramPacket(buf, buf.size)
          sock.receive(pkt)
          if (pkt.length >= 176 && buf[0] == 'R'.code.toByte()) {
            onPacket(buf, pkt.length)
          }
        } catch (_: java.net.SocketTimeoutException) { }
      }
    } finally {
      val unsub = """{"cmd":"unsubscribe","reply_port":0}""".toByteArray()
      runCatching { sock.send(DatagramPacket(unsub, unsub.size, dest, 7707)) }
    }
  }
}
```

- **렌더링 보간 권장**: `20 Hz`(`50 ms`) 패킷을 그대로 그리면 다소 끊겨 보일 수 있으므로, 안드로이드 렌더 루프(`60~120 fps`)에서 이전 프레임과 최신 프레임의 같은 `id` 객체를 `x, y` 선형 보간(`lerp`), `yaw` **최단 각도 보간(`wrapPi(b - a)`)**으로 렌더링하면 완전히 부드러운 테슬라급 움직임을 얻을 수 있습니다.

---

## 5. 녹화 영상·기타 로컬 탐색/외부 보고 경로

| 서비스 / 경로 | 포트 / 주소 | 역할 |
|---|---|---|
| 녹화 주행영상 (Carrot Web) | `GET :7000/api/v1/logs/segments/{segment}/video` | 저장된 세그먼트 영상 재생/다운로드 |
| 녹화 주행영상 (GRT Config) | `GET :7001/api/trajectory/video` | 궤적 비교용 `qcamera.ts` MP4 리먹스 제공 |
| `carrot_man` 기타 TCP | `7709`(경로 좌표 수신), `7710`(ZMQ), `7712`(내비 TCP), `7713`(내비 HTTP) | 주행영상 송신 없음 |
| `carrot_navi` WebSocket | `WS 7714` (`/api/navi/ws/v2/...`) | **반대 방향**: 내비 앱이 지도/아이콘 영상을 기기로 전송 |
| `avahi-daemon` (mDNS) | `UDP 5353` | `comma-41a910b8.local`, `_ssh._tcp:22` 광고 (`vendor=comma device=comma model=mici alias=comma mici`) |
| `cweb_push.py` | 외부 HTTPS POST (10s / IP 변경 시 즉시) | LAN 브로드캐스트가 **아니며**, `{deviceId, ip(wlan0), port: 7000}`을 외부 서버(`cwp.jominki354.live/report`, `/heartbeat`)로 보고 |

---

## 6. 클라이언트 연동 가이드 (최소 예제)

### A. UDP `7705` 탐색 수신 (Python)

```python
import json, socket

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("", 7705))

while True:
  raw, (sender_ip, _) = sock.recvfrom(4096)
  msg = json.loads(raw.decode("utf-8", "replace"))
  # carrot_man의 ip 필드는 tailscale0 주소가 들어갈 수 있으므로 sender_ip를 우선 사용
  kind = "navi_beacon" if msg.get("navi_debug") == 1 else "carrot_man"
  print(kind, sender_ip, msg)
```

### B. `:7000/api/v1/drive/video` 수신 핵심 규칙 (JS/TS 기준)

1. `new WebSocket("ws://<sender_ip>:7000/api/v1/drive/video")` 연결 (`binaryType = "arraybuffer"`).
2. `onmessage`가 호출될 때마다 **`ws.send("")` 빈 메시지 ACK**를 즉시 회신 (5초 미응답 시 서버가 종료).
3. 문자열 메시지는 `RoadVideoEvent` (`JSON.parse(ev.data).status`).
4. 바이너리 메시지는 `new DataView(ev.data)`로 `byte[0]` 확인(모두 Little-Endian):
   - `1` (`FORMAT`): `mimeLen = dv.getUint8(1)`, `mime = decode(slice(2, 2 + mimeLen))`, `initMp4 = slice(2 + mimeLen)`
   - `2` (`SCENE`): `frame = dv.getUint32(1, true)`, `facts = dv.getUint8(5)`, `valLen = dv.getUint32(6, true)`, `values = slice(10, 10 + valLen)`, `moofMdat = slice(10 + valLen)`
   - `3` (`VALUES`): `frame = dv.getUint32(1, true)`, `facts = dv.getUint8(5)`, `values = slice(6)`
5. MediaSource Extensions(MSE) 또는 WebCodecs 디코더에 `initMp4` → `moofMdat` 순으로 주입.

---

## 7. 보안 및 네트워크 주의사항

- `UDP 7705` / `7706` / `7707` / `7708`, `TCP 7714`, `:7000/ws/camera/road`는 기본적으로 **평문 전송(TLS 없음)** 이므로 신뢰된 로컬망(집 Wi-Fi, 차량 핫스팟, USB 테더링 등)에서만 사용해야 합니다.
- `UDP 7707` / `7708`은 브로드캐스트 증폭 및 외부 유입을 막기 위해 `127.0.0.0/8`, `192.168.0.0/16`, `172.16.0.0/12`, `100.64.0.0/10` 대역의 유니캐스트 주소만 허용합니다(셀룰러 `10.0.0.0/8`, 멀티캐스트, `*.255`, 공인 IP 거부).
- 외부(원격) 접속 시에는 Tailscale 또는 인증 프록시(예: GRT Portal Funnel `:8443` `Authorization: Bearer` / `HttpOnly; Secure` 세션 쿠키)를 통해 보호하세요.
- `carrot_man`의 `ip` 필드는 Tailscale 활성 시 `100.64.0.0/10` 주소가 들어갈 수 있으므로, 클라이언트 자동 탐색 구현 시 **`recvfrom`의 송신 IP(`sender_ip`) 또는 `navi_debug: 1` 비콘 중 RFC1918 대역(`192.168.x.x` 등)** 을 선택하는 것을 권장합니다.
- `cweb_push.py`는 `wlan0` IP와 `DongleId`를 외부 서버로 주기 보고하므로, 외부 보고를 원치 않는 환경에서는 별도 정책 확인이 필요합니다.
