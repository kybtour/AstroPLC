"""OCE(상위 운용장비) <-> ACM(본 장비) SICD UDP 패킷 형식 정의와 패킹/해석.

패킷 = 8바이트 헤더(순번 UINT32, 메시지ID UINT16, 길이 UINT16) + 본문 + UINT32 바이트합 체크섬.
OCE->ACM 명령은 32바이트(본문 20), ACM->OCE 상태는 68바이트(본문 56)이며 리틀엔디안이다.
"""

import struct
from typing import Dict, List, Optional


# "<" : 리틀엔디안
# ">" : 빅엔디안 / 네트워크 바이트 순서
ENDIAN = "<"


# OCE -> ACM : 20 bytes
# UINT32 + UINT8 12개 + UINT16 + UINT8 2개
OCE_TO_ACM_FMT = ENDIAN + "I12BH2B"


# ACM -> OCE : 56 bytes
# UINT32 + PBIT 16B + IBIT 16B + CBIT 4B + 상태 필드
ACM_TO_OCE_FMT = ENDIAN + "I16B16B4B6BH2BH4B"


OCE_TO_ACM_DATA_SIZE = struct.calcsize(OCE_TO_ACM_FMT)
ACM_TO_OCE_DATA_SIZE = struct.calcsize(ACM_TO_OCE_FMT)
HEADER_FMT = ENDIAN + "IHH"  # 순번, 메시지 ID, 본문 길이
HEADER_SIZE = struct.calcsize(HEADER_FMT)
CHECKSUM_SIZE = 4
OCE_TO_ACM_MESSAGE_ID = 0x0120
ACM_TO_OCE_MESSAGE_ID = 0x2001
OCE_TO_ACM_SIZE = HEADER_SIZE + OCE_TO_ACM_DATA_SIZE + CHECKSUM_SIZE
ACM_TO_OCE_SIZE = HEADER_SIZE + ACM_TO_OCE_DATA_SIZE + CHECKSUM_SIZE

assert OCE_TO_ACM_DATA_SIZE == 20 and OCE_TO_ACM_SIZE == 32
assert ACM_TO_OCE_DATA_SIZE == 56 and ACM_TO_OCE_SIZE == 68


class SicdPacketError(ValueError):
    """SICD 패킷 형식·범위·체크섬 오류."""
    pass


def _check_u8(value: int, name: str) -> int:
    """UINT8(0~255) 범위 검사."""
    if not isinstance(value, int) or not 0 <= value <= 0xFF:
        raise SicdPacketError(f"{name} must be UINT8 range 0..255, got {value!r}")
    return value


def _check_u16(value: int, name: str) -> int:
    """UINT16(0~65535) 범위 검사."""
    if not isinstance(value, int) or not 0 <= value <= 0xFFFF:
        raise SicdPacketError(f"{name} must be UINT16 range 0..65535, got {value!r}")
    return value


def _check_u32(value: int, name: str) -> int:
    """UINT32 범위 검사."""
    if not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise SicdPacketError(f"{name} must be UINT32 range 0..4294967295, got {value!r}")
    return value


def _check_fixed_u8_list(values: List[int], length: int, name: str) -> List[int]:
    """길이가 정확히 length인 UINT8 목록인지 검사한다."""
    if values is None:
        raise SicdPacketError(f"{name} is required")

    if len(values) != length:
        raise SicdPacketError(f"{name} must have {length} items, got {len(values)}")

    return [_check_u8(int(v), f"{name}[{i}]") for i, v in enumerate(values)]


def pack_icd_packet(payload: bytes, message_id: int, sequence_number: int) -> bytes:
    """ICD 패킷 생성: 8바이트 헤더 + N바이트 본문 + UINT32 바이트합 체크섬. 본문 길이는 4의 배수여야 한다."""
    if len(payload) % 4:
        raise SicdPacketError("ICD Data Length must be a multiple of 4")
    header = struct.pack(
        HEADER_FMT,
        _check_u32(sequence_number, "sequence_number"),
        _check_u16(message_id, "message_id"),
        _check_u16(len(payload), "data_length"),
    )
    return header + payload + struct.pack(ENDIAN + "I", sum(payload) & 0xFFFFFFFF)


def unpack_icd_packet(data: bytes, message_id: int, data_size: int):
    """명령을 적용하기 전에 크기, 메시지 ID, 길이, 체크섬을 검증하고 (순번, 본문)을 돌려준다."""
    expected_size = HEADER_SIZE + data_size + CHECKSUM_SIZE
    if len(data) != expected_size:
        raise SicdPacketError(f"ICD packet must be {expected_size} bytes, got {len(data)}")
    sequence, received_id, length = struct.unpack_from(HEADER_FMT, data)
    if received_id != message_id:
        raise SicdPacketError(
            f"ICD Message ID must be 0x{message_id:04X}, got 0x{received_id:04X}"
        )
    if length != data_size or length % 4:
        raise SicdPacketError(f"ICD Data Length must be {data_size}, got {length}")
    payload = data[HEADER_SIZE:HEADER_SIZE + length]
    checksum, = struct.unpack_from(ENDIAN + "I", data, HEADER_SIZE + length)
    expected_checksum = sum(payload) & 0xFFFFFFFF
    if checksum != expected_checksum:
        raise SicdPacketError(
            f"ICD checksum mismatch: expected {expected_checksum}, got {checksum}"
        )
    return sequence, payload


def unpack_oce_to_acm(data: bytes) -> Dict[str, int]:
    """
    OCE -> ACM 32 byte ICD 패킷 해석 (본문 20 byte).
    결과는 문자열이 아니라 int 값 dict.
    """

    if len(data) != OCE_TO_ACM_SIZE:
        raise SicdPacketError(
            f"OCE->ACM packet must be {OCE_TO_ACM_SIZE} bytes, got {len(data)}"
        )

    sequence, payload = unpack_icd_packet(
        data, OCE_TO_ACM_MESSAGE_ID, OCE_TO_ACM_DATA_SIZE
    )
    v = struct.unpack(OCE_TO_ACM_FMT, payload)

    return {
        "sequence_number": sequence,
        # 본문 Offset 0~3 (전체 패킷 Offset 8~11)
        "system_count": v[0],

        # Offset 4~15
        "system_mode": v[1],
        "ibit_cmd": v[2],
        "powerdown_cmd": v[3],
        "reserved1": v[4],
        "reserved2": v[5],
        "turbulence_cmd": v[6],
        "transmittance_cmd": v[7],
        "aerosol_cmd": v[8],
        "reserved_container_cmd": v[9],  # 미사용, 다른 필드 위치는 유지
        "high_power_laser_state": v[10],
        "sodium_laser_state": v[11],
        "wavelength": v[12],

        # Offset 16~17
        "optical_diameter_mm": v[13],

        # Offset 18~19
        "r0_cmd": v[14],
        "reserved3": v[15],
    }


def pack_acm_to_oce(
    *,
    system_count_return: int,
    sequence_number: int = 0,

    pbit: List[int],
    ibit: List[int],
    cbit: List[int],

    ibit_progress: int = 0x00,
    system_mode_return: int = 0x00,
    powerdown_return: int = 0x00,
    r0_return: int = 0x00,
    turbulence_state: int = 0x00,
    turbulence_countdown_sec: int = 0,
    wavelength_return: int = 0x00,
    optical_diameter_return_mm: int = 1500,
    transmittance_percent: int = 0,
    aerosol_supply_state: int = 0x00,
    reserved_container_state: int = 0x00,
    emergency_stop_state: int = 0x00,
) -> bytes:
    """
    ACM -> OCE 68 byte ICD 상태 패킷 생성 (본문 56 byte).

    PBIT / IBIT / CBIT 규칙:
        0 = Good / 정상
        1 = Fail / 불량
    """

    pbit = _check_fixed_u8_list(pbit, 16, "pbit")
    ibit = _check_fixed_u8_list(ibit, 16, "ibit")
    cbit = _check_fixed_u8_list(cbit, 4, "cbit")

    # 온도모사모듈 항목은 검사 결과와 관계없이 reserved=0x00.
    for index in (2, 13):
        pbit[index] = 0
    for index in (2, 13, 14):
        ibit[index] = 0
    # CBIT[0:3]은 실제 센서 점검 결과이고 CBIT[3]만 예약(0)이다.
    cbit[3] = 0

    payload = struct.pack(
        ACM_TO_OCE_FMT,

        # Offset 0~3
        _check_u32(system_count_return, "system_count_return"),

        # Offset 4~19
        *pbit,

        # Offset 20~35
        *ibit,

        # Offset 36~39
        *cbit,

        # Offset 40~45
        _check_u8(ibit_progress, "ibit_progress"),
        _check_u8(system_mode_return, "system_mode_return"),
        _check_u8(powerdown_return, "powerdown_return"),
        0x00,  # 예약
        _check_u8(r0_return, "r0_return"),
        _check_u8(turbulence_state, "turbulence_state"),

        # Offset 46~47
        _check_u16(turbulence_countdown_sec, "turbulence_countdown_sec"),

        # Offset 48~49
        0x00,  # 예약
        _check_u8(wavelength_return, "wavelength_return"),

        # Offset 50~51
        _check_u16(optical_diameter_return_mm, "optical_diameter_return_mm"),

        # Offset 52~55
        _check_u8(transmittance_percent, "transmittance_percent"),
        _check_u8(aerosol_supply_state, "aerosol_supply_state"),
        0x00,  # reserved (기존 매질 컨테이너 상태)
        _check_u8(emergency_stop_state, "emergency_stop_state"),
    )
    return pack_icd_packet(payload, ACM_TO_OCE_MESSAGE_ID, sequence_number)
