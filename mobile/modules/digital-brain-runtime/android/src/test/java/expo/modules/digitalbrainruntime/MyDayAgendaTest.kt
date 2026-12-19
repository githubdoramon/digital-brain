package expo.modules.digitalbrainruntime

import java.time.LocalDate
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class MyDayAgendaTest {
  @Test fun highlightsOnlyTasksDueOnTheBrowsedDate() {
    val day = LocalDate.of(2026, 12, 31)
    val row = JSONObject().put("kind", "task")
    assertFalse(dueOnSelectedDay(row, day))
    row.put("due_date", "2026-12-31")
    assertTrue(dueOnSelectedDay(row, day))
    assertFalse(dueOnSelectedDay(row, day.plusDays(1)))
    row.put("kind", "event")
    assertFalse(dueOnSelectedDay(row, day))
  }

  private fun page(start: Int, count: Int, more: Boolean) = JSONObject().apply {
    put("items", JSONArray().apply {
      for (i in start until start + count) put(JSONObject().put("kind", "task").put("id", i.toString()))
    })
    put("has_more", more)
    put("pending", 3)
  }

  @Test fun readsAllOffsetsInOrderForOneScrollableSnapshot() {
    val offsets = mutableListOf<Int>()
    val result = readMyDayAgenda { offset ->
      offsets.add(offset)
      page(offset, if (offset < 100) 50 else 1, offset < 100)
    }
    assertEquals(listOf(0, 50, 100), offsets)
    val rows = result.getJSONArray("items")
    assertEquals((0..100).toList(), (0 until rows.length()).map { rows.getJSONObject(it).getInt("id") })
    assertEquals(3, result.getInt("pending"))
    assertFalse(result.getBoolean("has_more"))
  }

  @Test fun overlapDoesNotDuplicateRowsAndDistinctProjectMembershipsSurvive() {
    val result = readMyDayAgenda { offset ->
      if (offset == 0) page(0, 2, true) else page(1, 2, false).apply {
        getJSONArray("items").put(JSONObject().put("kind", "task").put("id", "1").put("project_id", "p"))
      }
    }
    val rows = result.getJSONArray("items")
    assertEquals(listOf("0", "1", "2", "1"), (0 until rows.length()).map { rows.getJSONObject(it).getString("id") })
  }

  @Test(expected = IllegalStateException::class)
  fun rejectsEmptyContinuationRatherThanFetchingSameOffsetAgain() {
    readMyDayAgenda { offset -> page(offset, if (offset == 0) 50 else 0, true) }
  }
}
