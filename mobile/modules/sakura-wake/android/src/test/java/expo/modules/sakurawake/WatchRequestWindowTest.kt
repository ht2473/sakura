package expo.modules.sakurawake

import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.Executors

class WatchRequestWindowTest {
  @Test fun reconnectResendsReceiptButDoesNotReprocessAudio() {
    val window = WatchRequestWindow()
    assertTrue(window.claim("env_1", 0))
    assertFalse(window.claim("env_1", 8000))
    assertTrue(window.claim("env_2", 8000))
    assertTrue(window.claim("env_1", 31000))
    assertTrue(window.claim(null, 32000))
    assertTrue(window.claim(null, 32000))
  }

  @Test fun parallelConnectionsOnlyClaimOnce() {
    val window = WatchRequestWindow()
    val workers = Executors.newFixedThreadPool(4)
    try {
      val futures = List(25) { workers.submit<Boolean> { window.claim("pinch_1", 15L) } }
      assertEquals(1, futures.count { it.get() })
    } finally { workers.shutdownNow() }
  }
}
