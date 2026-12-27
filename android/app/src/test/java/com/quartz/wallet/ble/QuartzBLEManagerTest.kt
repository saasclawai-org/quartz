package com.quartz.wallet.ble

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.util.UUID

/**
 * Pure JVM unit tests for QuartzBLEManager companion-object UUIDs.
 *
 * No Android runtime required — these tests only touch [java.util.UUID]
 * and the string constants declared in the companion object.
 */
class QuartzBLEManagerTest {

    // The canonical Bluetooth Base UUID prefix/suffix
    private val baseSuffix = "-0000-1000-8000-00805f9b34fb"

    private fun expected(hex: String): UUID =
        UUID.fromString("$hex$baseSuffix")

    @Test
    fun pinSetUuid_isCorrect() {
        assertEquals(
            expected("00000a06"),
            QuartzBLEManager.PIN_SET_UUID
        )
    }

    @Test
    fun pinUnlockUuid_isCorrect() {
        assertEquals(
            expected("00000a07"),
            QuartzBLEManager.PIN_UNLOCK_UUID
        )
    }

    @Test
    fun pinStatusUuid_isCorrect() {
        assertEquals(
            expected("00000a08"),
            QuartzBLEManager.PIN_STATUS_UUID
        )
    }

    @Test
    fun seedUuid_isCorrect() {
        assertEquals(
            expected("00000a04"),
            QuartzBLEManager.SEED_UUID
        )
    }

    @Test
    fun confirmUuid_isCorrect() {
        assertEquals(
            expected("00000a05"),
            QuartzBLEManager.CONFIRM_UUID
        )
    }

    // ── Bonus: verify the service and other UUIDs are consistent ───────

    @Test
    fun serviceUuid_isCorrect() {
        assertEquals(
            expected("00000a01"),
            QuartzBLEManager.SERVICE_UUID
        )
    }

    @Test
    fun statsUuid_isCorrect() {
        assertEquals(
            expected("00000a02"),
            QuartzBLEManager.STATS_UUID
        )
    }

    @Test
    fun addressUuid_isCorrect() {
        assertEquals(
            expected("00000a03"),
            QuartzBLEManager.ADDRESS_UUID
        )
    }

    @Test
    fun allUuids_useBluetoothBaseUuid() {
        val all = listOf(
            QuartzBLEManager.SERVICE_UUID,
            QuartzBLEManager.STATS_UUID,
            QuartzBLEManager.ADDRESS_UUID,
            QuartzBLEManager.SEED_UUID,
            QuartzBLEManager.CONFIRM_UUID,
            QuartzBLEManager.PIN_SET_UUID,
            QuartzBLEManager.PIN_UNLOCK_UUID,
            QuartzBLEManager.PIN_STATUS_UUID
        )
        // Every UUID should end with the standard Bluetooth base suffix
        for (uuid in all) {
            val str = uuid.toString()
            assert(str.endsWith("00805f9b34fb")) {
                "$str does not use Bluetooth base UUID suffix"
            }
        }
    }

    @Test
    fun allUuids_areDistinct() {
        val all = listOf(
            QuartzBLEManager.SERVICE_UUID,
            QuartzBLEManager.STATS_UUID,
            QuartzBLEManager.ADDRESS_UUID,
            QuartzBLEManager.SEED_UUID,
            QuartzBLEManager.CONFIRM_UUID,
            QuartzBLEManager.PIN_SET_UUID,
            QuartzBLEManager.PIN_UNLOCK_UUID,
            QuartzBLEManager.PIN_STATUS_UUID
        )
        assertEquals(all.size, all.toSet().size)
    }

    // ── parseStats length guard (2026-12-27 audit, LOW-5) ──────────────
    // The function lives in the companion object precisely so these run on a
    // plain JVM: the class itself cannot be built here (its fields need a real
    // Context and a Looper). Before the guard, a value under 16 bytes threw
    // BufferUnderflowException from the BLE callback and killed the app.

    private fun le32(v: Long): ByteArray = byteArrayOf(
        (v and 0xFF).toByte(),
        ((v shr 8) and 0xFF).toByte(),
        ((v shr 16) and 0xFF).toByte(),
        ((v shr 24) and 0xFF).toByte()
    )

    @Test
    fun parseStats_emptyValue_isNull() {
        assertNull(QuartzBLEManager.parseStats(ByteArray(0)))
    }

    @Test
    fun parseStats_nullValue_isNull() {
        assertNull(QuartzBLEManager.parseStats(null))
    }

    @Test
    fun parseStats_shortValue_isNull() {
        // every length below the four uint32 it reads
        for (len in 1..15) {
            assertNull("length $len", QuartzBLEManager.parseStats(ByteArray(len)))
        }
    }

    @Test
    fun parseStats_exactly16Bytes_parsesLittleEndianUnsigned() {
        val stats = QuartzBLEManager.parseStats(
            le32(1L) + le32(0x01020304L) + le32(0xFFFFFFFFL) + le32(600L)
        )
        assertEquals(1L, stats?.hashCount)
        assertEquals(0x01020304L, stats?.hashRate)
        assertEquals(4294967295L, stats?.blocksFound)
        assertEquals(600L, stats?.uptimeSeconds)
    }

    @Test
    fun parseStats_longerValue_readsOnlyTheFirst16Bytes() {
        val stats = QuartzBLEManager.parseStats(
            le32(7L) + le32(8L) + le32(9L) + le32(10L) + ByteArray(4) { 0x55 }
        )
        assertEquals(7L, stats?.hashCount)
        assertEquals(8L, stats?.hashRate)
        assertEquals(9L, stats?.blocksFound)
        assertEquals(10L, stats?.uptimeSeconds)
    }
}