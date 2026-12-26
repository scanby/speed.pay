package com.nequipos.agent

import com.nequipos.agent.power.OemPowerHelper
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class OemPowerHelperTest {
    @Test
    fun `manufacturer aliases map to one family regardless of case`() {
        val families = mapOf(
            "Xiaomi / Redmi / POCO" to listOf("Xiaomi", "redmi", "POCO"),
            "Samsung" to listOf("samsung"),
            "Huawei / Honor" to listOf("HUAWEI", "HONOR"),
            "Oppo / Realme / OnePlus" to listOf("OPPO", "realme", "OnePlus"),
            "Vivo" to listOf("vivo"),
            "Motorola" to listOf("motorola")
        )
        for ((name, manufacturers) in families) {
            for (manufacturer in manufacturers) {
                assertEquals(name, OemPowerHelper.getOemDisplayName(manufacturer))
            }
        }
    }

    @Test
    fun `unknown manufacturer gets generic steps`() {
        assertEquals("Google", OemPowerHelper.getOemDisplayName("google"))
        assertEquals("Android", OemPowerHelper.getOemDisplayName(""))
        assertEquals("Android", OemPowerHelper.getOemDisplayName("Unknown"))
        assertEquals("Android", OemPowerHelper.getOemDisplayName("generic"))
        assertEquals("Android", OemPowerHelper.getOemDisplayName("android"))
        val generic = OemPowerHelper.getOemPowerSteps("google")
        assertTrue(generic.isNotEmpty())
        assertNotEquals(generic, OemPowerHelper.getOemPowerSteps("xiaomi"))
    }
}
