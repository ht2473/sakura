package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test

class PhoneControlsTest {
  @Test fun unknownAndMissingIdDoNotAct() {
    val controls = PhoneControls()
    assertFalse(controls.apply(null, "mute") { fail() })
    assertFalse(controls.apply("1", "other") { fail() })
    assertTrue(controls.canSpeak(true))
  }

  @Test fun retryCannotStopNextReplyOrUndoNewerSetting() {
    val controls = PhoneControls()
    var stops = 0
    assertTrue(controls.apply("a", "stop") { stops++ })
    assertTrue(controls.apply("a", "stop") { stops++ })
    assertFalse(controls.apply("a", "mute") { stops++ })
    assertTrue(controls.apply("b", "mute") { stops++ })
    assertFalse(controls.canSpeak(true))
    assertTrue(controls.apply("c", "unmute") { fail() })
    assertTrue(controls.apply("b", "mute") { stops++ })
    assertTrue(controls.canSpeak(true))
    assertFalse(controls.canSpeak(false))
    assertEquals(2, stops)
  }
}
