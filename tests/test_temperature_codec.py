"""Checks for the skin-temperature codec (``big_data`` + ``temperature``)."""

from __future__ import annotations

from colmi_codec import big_data, date_utils, temperature


def test_crc16_modbus() -> None:
    # The standard CRC-16/MODBUS check value: CRC("123456789") == 0x4B37.
    assert big_data.crc16(b"123456789") == 0x4B37, "MODBUS check string"
    # The R09's real 0x25 request payload is the single byte 0x02.
    assert big_data.crc16(bytearray([0x02])) == 0x813E, "request payload CRC"
    # The R09's empty 0x25 reply payload is 00 1e.
    assert big_data.crc16(bytearray([0x00, 0x1E])) == 0xB881, "empty reply CRC"


def test_request_frame() -> None:
    # Golden request from the protocol doc: bc 25 01 00 3e 81 02.
    frame = big_data.build_request(big_data.TYPE_TEMPERATURE, bytearray([0x02]))
    assert frame == bytearray([0xBC, 0x25, 0x01, 0x00, 0x3E, 0x81, 0x02]), (
        f"request frame mismatch: {frame.hex(' ')}"
    )
    # The codec's read packet for "2 days ago" must reproduce that exact frame.
    assert temperature.read_temperature_packet(2) == frame, (
        "read_temperature_packet(2) != golden request"
    )
    # days_ago selects the single payload byte.
    assert temperature.read_temperature_packet(0)[6] == 0x00


def _reassemble(chunks: list[bytes]) -> list[tuple[int, bytes]]:
    reassembler = big_data.BigDataReassembler()
    out: list[tuple[int, bytes]] = []
    for chunk in chunks:
        out.extend(reassembler.feed(bytearray(chunk)))
    return out


def test_reassembler_whole_frame() -> None:
    golden = bytearray([0xBC, 0x25, 0x02, 0x00, 0x81, 0xB8, 0x00, 0x1E])
    frames = _reassemble([bytes(golden)])
    assert frames == [(0x25, b"\x00\x1e")], f"whole frame: {frames}"


def test_reassembler_fragments_concatenate() -> None:
    block = bytearray([0x00, 0x1E] + [0x00] * 48)
    frame = big_data.build_request(big_data.TYPE_TEMPERATURE, block)
    assert len(frame) == big_data.HEADER_LEN + 50 == 56
    chunks = [bytes(frame[0:20]), bytes(frame[20:40]), bytes(frame[40:])]
    frames = _reassemble(chunks)
    assert frames == [(0x25, bytes(block))], f"fragmented: {frames}"


def test_reassembler_two_frames_in_one_feed() -> None:
    a = big_data.build_request(big_data.TYPE_TEMPERATURE, bytearray([0x00]))
    b = big_data.build_request(big_data.TYPE_SLEEP, bytearray([0x07]))
    both = bytearray(a) + bytearray(b)
    frames = _reassemble([bytes(both)])
    assert frames == [(0x25, b"\x00"), (0x27, b"\x07")], f"two-in-one: {frames}"


def test_reassembler_resyncs_past_junk() -> None:
    good = big_data.build_request(big_data.TYPE_TEMPERATURE, bytearray([0x00]))
    frames = _reassemble([bytes(bytearray([0x00, 0x11])) + bytes(good)])
    assert frames == [(0x25, b"\x00")], f"resync: {frames}"


def test_reassembler_drops_bad_crc_keeps_next() -> None:
    good = big_data.build_request(big_data.TYPE_TEMPERATURE, bytearray([0x00]))
    bad = bytearray(good)
    bad[-1] ^= 0xFF  # break the payload so the CRC no longer matches
    frames = _reassemble([bytes(bad) + bytes(good)])
    assert frames == [(0x25, b"\x00")], f"bad crc dropped: {frames}"


def test_block_decode_raw_to_degc_and_slot_time() -> None:
    block = bytearray([0, 0x1E] + [0x00] * 48)
    block[2 + 29] = 0xA9
    logs = temperature.parse_temperature_blocks(block)
    assert len(logs) == 1, f"one block -> one log, got {len(logs)}"
    log = logs[0]
    assert log.slot_minutes == 30, f"step byte 0x1e -> 30, got {log.slot_minutes}"
    assert log.values[29] == 0xA9, "raw kept as-is at slot 29"

    samples = log.samples_with_times()
    assert len(samples) == 1, f"only the one non-zero slot, got {len(samples)}"
    degc, ts = samples[0]
    # raw 0xa9 (169) -> 169/10 + 20 = 36.9 C, slot 29 -> 14:30.
    assert abs(degc - 36.9) < 1e-6, f"decode 36.9 C, got {degc}"
    assert ts.hour == 14 and ts.minute == 30, f"slot 29 -> 14:30, got {ts.time()}"
    assert ts.date() == date_utils.start_of_day(date_utils.now()).date(), (
        "today block anchors to today"
    )


def test_short_payload_yields_no_logs() -> None:
    # The ring's "nothing recorded" answer (00 1e) is shorter than a block.
    assert temperature.parse_temperature_blocks(bytearray([0x00, 0x1E])) == []


def test_pref_packet_layout() -> None:
    read = temperature.read_temp_pref_packet()
    assert len(read) == 16, "pref read packet is 16 bytes"
    assert read[0] == 0x3A and read[1] == 0x03 and read[2] == 0x01, (
        f"read 3a 03 01, got {read[0:3].hex(' ')}"
    )
    assert read[15] == (read[0] + read[1] + read[2]) & 0xFF, "read crc"

    on = temperature.write_temp_pref_packet(True)
    assert on[0] == 0x3A and on[1] == 0x03 and on[2] == 0x02 and on[3] == 0x01, (
        f"write-on 3a 03 02 01, got {on[0:4].hex(' ')}"
    )
    off = temperature.write_temp_pref_packet(False)
    assert off[3] == 0x00, f"write-off enable byte 0, got {off[3]}"


def test_pref_parse_byte3() -> None:
    # Doc example: after turning it on the ring answers 3a 03 01 01 ...
    assert (
        temperature.parse_temp_pref_reply(bytearray([0x3A, 0x03, 0x01, 0x01, 0, 0]))
        is True
    )
    assert (
        temperature.parse_temp_pref_reply(bytearray([0x3A, 0x03, 0x01, 0x00, 0, 0]))
        is False
    )
