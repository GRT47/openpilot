# 로컬 네트워크 브로드캐스트(UDP 7705) 및 온디맨드 실시간 영상 스트리밍 명세

이 문서는 carrotpilot(`carrot-wip`)이 로컬 네트워크(LAN)에서 송신하는 **UDP `7705` 브로드캐스트(및 연동 포트 `7706`)** 와, 외부 클라이언트가 접속할 때만 송신하는 **온디맨드 실시간 주행영상 스트리밍 경로 3가지**의 프로토콜·와이어 포맷·동작 조건·알려진 이슈를 소스 코드 및 실기기(`comma mici`) 기준으로 정리한 기술 레퍼런스입니다.

> **핵심 요약**
> - 수신자 없이 로컬망에 영상을 상시 뿌리는(UDP 브로드캐스트형) 영상 송신 로직은 **없습니다.**
> - 상시 로컬망 브로드캐스트는 **UDP `7705` JSON**(기기/주행 요약 + 내비 수신기 탐색 비콘)만 동작합니다.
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
4. [녹화 영상·기타 로컬 탐색/외부 보고 경로](#4-녹화-영상기타-로컬-탐색외부-보고-경로)
5. [클라이언트 연동 가이드 (최소 예제)](#5-클라이언트-연동-가이드-최소-예제)
6. [보안 및 네트워크 주의사항](#6-보안-및-네트워크-주의사항)

---

## 1. 전체 구조 및 포트 한눈에 보기

```mermaid
flowchart LR
  subgraph Device["comma 기기 (예: 192.168.1.124)"]
    CM["carrot_man.py"]
    CN["carrot_navi.py"]
    CW["carrot-web native (:7000)"]
    WR["carrot_webrtcd (:5001)"]
    XG["xiaoge_data.py (:7711 / :8082)"]
    CP["cweb_push.py"]
    AV["avahi-daemon (:5353)"]
  end

  CM -- "UDP 7705 (1s / 연결 시 0.2s)" --> LAN["로컬망 (브로드캐스트)"]
  CN -- "UDP 7705 (1s, 전 IPv4 I/F)" --> LAN
  APP["휴대폰 내비 / 클라이언트"] -- "UDP 7706 (JSON)" --> CM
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
| `carrot_man` 내비/제어 수신 | `UDP 7706` | 앱 → 기기 | **활성** | 상시 | `openpilot/selfdrive/carrot/carrot_serv.py` |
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
| `navi_debug` | `int` | 상수 | `0` | `carrot_man` 패킷 식별자 |
| `navi_http_port` | `int` | `NAVI_HTTP_PORT` | `7713` | 내비 HTTP 수신 포트 |
| `log_carrot` | `str` | `carState.logCarrot` | `""` | Carrot 상태 로그 문자열 |
| `v_cruise_kph` | `float \| int` | `carState.vCruise` | `0` | 설정 크루즈 속도 (km/h) |
| `carcruiseSpeed` | `float \| int` | `cruiseState.speed * 3.6` | `0` | 차량 크루즈 속도 (km/h) |
| `v_ego_kph` | `int` | `int(carState.vEgoCluster * 3.6 + 0.5)` | `0` | 계기판 기준 차속 (km/h) |
| `tbt_dist` | `int \| float` | `carrot_serv.xDistToTurn` | `0` | 다음 회전 안내 잔여 거리 |
| `sdi_dist` | `int \| float` | `carrot_serv.xSpdDist` | `0` | 단속 구간 잔여 거리 |
| `active` | `bool` | `selfdriveState.active` | `false` | 주행 제어 활성화 여부 |
| `xState` | `int` | `longitudinalPlan.xState` | `0` | 종방향 제어 상태 |
| `trafficState` | `int` | `longitudinalPlan.trafficState` | `0` | 신호등/정차 상태 |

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
FROM=192.168.1.124 LEN=299 BODY={"Carrot2": "0.11.1", "IsOnroad": false, "CarrotRouteActive": false, "ip": "100.69.123.38", "port": 7706, "navi_debug": 0, "navi_http_port": 7713, "log_carrot": "", "v_cruise_kph": 0, "carcruiseSpeed": 0, "v_ego_kph": 0, "tbt_dist": 0, "sdi_dist": 0, "active": false, "xState": 0, "trafficState": 0}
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

## 4. 녹화 영상·기타 로컬 탐색/외부 보고 경로

| 서비스 / 경로 | 포트 / 주소 | 역할 |
|---|---|---|
| 녹화 주행영상 (Carrot Web) | `GET :7000/api/v1/logs/segments/{segment}/video` | 저장된 세그먼트 영상 재생/다운로드 |
| 녹화 주행영상 (GRT Config) | `GET :7001/api/trajectory/video` | 궤적 비교용 `qcamera.ts` MP4 리먹스 제공 |
| `carrot_man` 기타 TCP | `7709`(경로 좌표 수신), `7710`(ZMQ), `7712`(내비 TCP), `7713`(내비 HTTP) | 주행영상 송신 없음 |
| `carrot_navi` WebSocket | `WS 7714` (`/api/navi/ws/v2/...`) | **반대 방향**: 내비 앱이 지도/아이콘 영상을 기기로 전송 |
| `avahi-daemon` (mDNS) | `UDP 5353` | `comma-41a910b8.local`, `_ssh._tcp:22` 광고 (`vendor=comma device=comma model=mici alias=comma mici`) |
| `cweb_push.py` | 외부 HTTPS POST (10s / IP 변경 시 즉시) | LAN 브로드캐스트가 **아니며**, `{deviceId, ip(wlan0), port: 7000}`을 외부 서버(`cwp.jominki354.live/report`, `/heartbeat`)로 보고 |

---

## 5. 클라이언트 연동 가이드 (최소 예제)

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

## 6. 보안 및 네트워크 주의사항

- `UDP 7705` / `7706`, `TCP 7714`, `:7000/ws/camera/road`는 기본적으로 **평문 전송(TLS 없음)** 이므로 신뢰된 로컬망(집 Wi-Fi, 차량 핫스팟, USB 테더링 등)에서만 사용해야 합니다.
- 외부(원격) 접속 시에는 Tailscale 또는 인증 프록시(예: GRT Portal Funnel `:8443` `Authorization: Bearer` / `HttpOnly; Secure` 세션 쿠키)를 통해 보호하세요.
- `carrot_man`의 `ip` 필드는 Tailscale 활성 시 `100.64.0.0/10` 주소가 들어갈 수 있으므로, 클라이언트 자동 탐색 구현 시 **`recvfrom`의 송신 IP(`sender_ip`) 또는 `navi_debug: 1` 비콘 중 RFC1918 대역(`192.168.x.x` 등)** 을 선택하는 것을 권장합니다.
- `cweb_push.py`는 `wlan0` IP와 `DongleId`를 외부 서버로 주기 보고하므로, 외부 보고를 원치 않는 환경에서는 별도 정책 확인이 필요합니다.
