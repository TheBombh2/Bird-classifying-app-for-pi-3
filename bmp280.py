"""Pure-Python BMP280 I2C driver using smbus2 (temperature + pressure, no humidity).

BMP280 does not have a humidity sensor, so rh_in is always None.
Auto-detects I2C address 0x76 or 0x77 on bus 1.
"""

from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ClimateReading:
    t_in: float | None
    rh_in: float | None = None
    t_out: float | None = None
    rh_out: float | None = None
    pressure_hpa: float | None = None


class ClimateSensor(Protocol):
    def read(self) -> ClimateReading: ...
    def close(self) -> None: ...


class BMP280Sensor:
    """Direct register-level BMP280 driver over smbus2 (no Adafruit/Blinka required)."""

    REG_ID = 0xD0
    REG_CALIB_START = 0x88
    REG_STATUS = 0xF3
    REG_CTRL_MEAS = 0xF4
    REG_CONFIG = 0xF5
    REG_DATA_START = 0xF7
    VALID_CHIP_IDS = {0x58, 0x56, 0x57, 0x60}  # BMP280 (0x58/56/57) & BME280 (0x60)

    def __init__(self, bus_num: int = 1, address: int | None = None) -> None:
        self.bus_num = bus_num
        self.requested_address = address
        self.address: int | None = address
        self._bus = None
        self._calib: tuple[int, ...] | None = None

    def _ensure_initialized(self) -> None:
        if self._bus is not None and self._calib is not None:
            return

        import smbus2  # Installed via python3-smbus2 on Raspberry Pi

        if self._bus is None:
            self._bus = smbus2.SMBus(self.bus_num)

        candidates = (
            [self.requested_address]
            if self.requested_address is not None
            else [0x76, 0x77]
        )

        last_err: Exception | None = None
        for addr in candidates:
            try:
                chip_id = self._bus.read_byte_data(addr, self.REG_ID)
                if chip_id in self.VALID_CHIP_IDS:
                    self.address = addr
                    self._load_calibration()
                    self._configure()
                    return
                last_err = RuntimeError(
                    f"Unexpected chip ID 0x{chip_id:02X} at I2C 0x{addr:02X}"
                )
            except Exception as exc:
                last_err = exc

        raise RuntimeError(
            f"BMP280 not detected on I2C bus {self.bus_num} "
            f"(checked {[hex(c) for c in candidates]}): {last_err}"
        )

    def _load_calibration(self) -> None:
        assert self._bus is not None and self.address is not None
        raw = bytes(self._bus.read_i2c_block_data(self.address, self.REG_CALIB_START, 24))
        # dig_T1 (H), dig_T2 (h), dig_T3 (h), dig_P1 (H), dig_P2..dig_P9 (8*h)
        self._calib = struct.unpack("<HhhHhhhhhhhh", raw)

    def _configure(self) -> None:
        assert self._bus is not None and self.address is not None
        # Disable IIR filter & standby in config (forced mode triggers fresh reads on demand)
        self._bus.write_byte_data(self.address, self.REG_CONFIG, 0x00)

    def _trigger_forced_measurement(self) -> None:
        assert self._bus is not None and self.address is not None
        # ctrl_meas: osrs_t x2 (0b010 << 5), osrs_p x4 (0b011 << 2), forced mode (0b01)
        self._bus.write_byte_data(
            self.address, self.REG_CTRL_MEAS, (0b010 << 5) | (0b011 << 2) | 0b01
        )
        # Wait for conversion to finish (typically ~12-15 ms; max 60 ms timeout)
        deadline = time.monotonic() + 0.06
        time.sleep(0.012)
        while time.monotonic() < deadline:
            status = self._bus.read_byte_data(self.address, self.REG_STATUS)
            if (status & 0x08) == 0:
                return
            time.sleep(0.002)

    def read(self) -> ClimateReading:
        try:
            self._ensure_initialized()
            assert self._bus is not None and self.address is not None and self._calib is not None
            self._trigger_forced_measurement()
            data = self._bus.read_i2c_block_data(self.address, self.REG_DATA_START, 6)
        except Exception:
            # Force re-init on next attempt if sensor was unplugged and re-plugged
            self._calib = None
            raise

        adc_p = (data[0] << 12) | (data[1] << 4) | (data[2] >> 4)
        adc_t = (data[3] << 12) | (data[4] << 4) | (data[5] >> 4)

        if adc_t == 0x80000:
            raise RuntimeError("BMP280 returned invalid raw temperature (0x80000)")

        dig_t1, dig_t2, dig_t3 = self._calib[0], self._calib[1], self._calib[2]
        dig_p1, dig_p2, dig_p3, dig_p4, dig_p5, dig_p6, dig_p7, dig_p8, dig_p9 = (
            self._calib[3:12]
        )

        # Bosch BMP280 datasheet Section 4.2.3 floating-point compensation
        var1 = (adc_t / 16384.0 - dig_t1 / 1024.0) * dig_t2
        var2 = ((adc_t / 131072.0 - dig_t1 / 8192.0) ** 2) * dig_t3
        t_fine = var1 + var2
        temp_c = t_fine / 5120.0

        pressure_hpa: float | None = None
        if adc_p != 0x80000:
            p_var1 = (t_fine / 2.0) - 64000.0
            p_var2 = p_var1 * p_var1 * dig_p6 / 32768.0
            p_var2 = p_var2 + p_var1 * dig_p5 * 2.0
            p_var2 = (p_var2 / 4.0) + (dig_p4 * 65536.0)
            p_var1 = (dig_p3 * p_var1 * p_var1 / 524288.0 + dig_p2 * p_var1) / 524288.0
            p_var1 = (1.0 + p_var1 / 32768.0) * dig_p1
            if p_var1 != 0.0:
                p = 1048576.0 - adc_p
                p = (p - (p_var2 / 4096.0)) * 6250.0 / p_var1
                p_var1 = dig_p9 * p * p / 2147483648.0
                p_var2 = p * dig_p8 / 32768.0
                p = p + (p_var1 + p_var2 + dig_p7) / 16.0
                pressure_hpa = round(p / 100.0, 2)

        return ClimateReading(
            t_in=round(temp_c, 2),
            rh_in=None,
            t_out=None,
            rh_out=None,
            pressure_hpa=pressure_hpa,
        )

    def close(self) -> None:
        if self._bus is not None:
            try:
                self._bus.close()
            finally:
                self._bus = None
                self._calib = None


class SimulatedBMP280:
    """Simulated single BMP280 sensor for development/testing."""

    def __init__(self, base_temp_c: float = 21.5, fail_every: int = 0) -> None:
        self.base_temp_c = base_temp_c
        self.fail_every = fail_every
        self._reads = 0

    def read(self) -> ClimateReading:
        self._reads += 1
        if self.fail_every > 0 and self._reads % self.fail_every == 0:
            raise OSError("Simulated BMP280 I2C read failure")
        temp = self.base_temp_c + 0.4 * math.sin(self._reads * 0.5)
        pressure = 1013.25 + 0.2 * math.cos(self._reads * 0.3)
        return ClimateReading(
            t_in=round(temp, 2),
            rh_in=None,
            t_out=None,
            rh_out=None,
            pressure_hpa=round(pressure, 2),
        )

    def close(self) -> None:
        pass
