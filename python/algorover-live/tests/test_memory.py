from __future__ import annotations

import sys
import unittest

from algorover.platform import memory

GB = 1024 ** 3


class AvailableMemoryTests(unittest.TestCase):
    def test_linux_reads_mem_available(self) -> None:
        text = "MemTotal:       16371752 kB\nMemFree:         1000000 kB\nMemAvailable:    2097152 kB\nBuffers: 1 kB\n"
        self.assertEqual(memory.parse_meminfo(text), 2 * GB)
        self.assertIsNone(memory.parse_meminfo("MemTotal: 1 kB\n"))

    def test_macos_counts_pages_that_can_be_handed_out(self) -> None:
        text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                "Pages free:                               10000.\n"
                "Pages active:                            400000.\n"
                "Pages inactive:                           20000.\n"
                "Pages speculative:                         5000.\n"
                "Pages wired down:                        100000.\n"
                "Pages purgeable:                           1000.\n")
        self.assertEqual(memory.parse_vm_stat(text), 16384 * 36000)
        self.assertIsNone(memory.parse_vm_stat("unexpected"))

    def test_this_machine_can_be_read(self) -> None:
        value = memory.available_memory_bytes()
        if sys.platform.startswith(("linux", "darwin", "win32")):
            self.assertIsInstance(value, int)
            self.assertGreater(value, 0)

    def test_the_warning_turns_on_below_the_line_and_off_only_well_above_it(self) -> None:
        self.assertFalse(memory.memory_low(None, True))            # unreadable: never warn
        self.assertFalse(memory.memory_low(memory.LOW_BYTES, False))
        self.assertTrue(memory.memory_low(memory.LOW_BYTES - 1, False))
        self.assertTrue(memory.memory_low(memory.LOW_BYTES + 1, True))   # still under the clear line
        self.assertFalse(memory.memory_low(memory.CLEAR_BYTES, True))


if __name__ == "__main__":
    unittest.main()
