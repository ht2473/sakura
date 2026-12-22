package expo.modules.sakurawake

import java.math.BigInteger
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.SecureRandom

/**
 * Pure-Kotlin Noise_IK_25519_ChaChaPoly_BLAKE2s + sakura-securechannel/1 framing.
 * Matches desktop/core/securechannel/{noise,frames,channel}.py and mobile/src/api/secure/
 * byte-for-byte with zero external crypto dependencies.
 */
class NoiseProtocolException(message: String) : Exception(message)

internal object Blake2s256 {
  private val IV = intArrayOf(
    0x6A09E667, -0x4498517B, 0x3C6EF372, -0x5AB00AC6,
    0x510E527F, -0x64FA9774, 0x1F83D9AB, 0x5BE0CD19
  )

  private val SIGMA = arrayOf(
    intArrayOf(0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15),
    intArrayOf(14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3),
    intArrayOf(11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4),
    intArrayOf(7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8),
    intArrayOf(9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13),
    intArrayOf(2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9),
    intArrayOf(12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11),
    intArrayOf(13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10),
    intArrayOf(6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5),
    intArrayOf(10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0)
  )

  fun hash(data: ByteArray): ByteArray {
    val h = IV.copyOf()
    h[0] = h[0] xor 0x01010020 // fanout=1, depth=1, digest_len=32, key_len=0

    var offset = 0
    var bytesCompressed = 0L
    val block = ByteArray(64)

    if (data.isEmpty()) {
      compress(h, block, 0L, isLast = true)
    } else {
      while (offset < data.size) {
        val remaining = data.size - offset
        val take = minOf(64, remaining)
        val isLast = offset + take >= data.size
        block.fill(0)
        System.arraycopy(data, offset, block, 0, take)
        bytesCompressed += take.toLong()
        compress(h, block, bytesCompressed, isLast)
        offset += take
      }
    }

    val out = ByteArray(32)
    val bb = ByteBuffer.wrap(out).order(ByteOrder.LITTLE_ENDIAN)
    for (i in 0 until 8) bb.putInt(h[i])
    return out
  }

  private fun compress(h: IntArray, block: ByteArray, t: Long, isLast: Boolean) {
    val m = IntArray(16)
    val bb = ByteBuffer.wrap(block).order(ByteOrder.LITTLE_ENDIAN)
    for (i in 0 until 16) m[i] = bb.getInt()

    val v = IntArray(16)
    for (i in 0 until 8) {
      v[i] = h[i]
      v[i + 8] = IV[i]
    }
    v[12] = v[12] xor (t and 0xFFFFFFFFL).toInt()
    v[13] = v[13] xor (t ushr 32).toInt()
    if (isLast) {
      v[14] = v[14].inv()
    }

    for (r in 0 until 10) {
      val s = SIGMA[r]
      g(v, 0, 4, 8, 12, m[s[0]], m[s[1]])
      g(v, 1, 5, 9, 13, m[s[2]], m[s[3]])
      g(v, 2, 6, 10, 14, m[s[4]], m[s[5]])
      g(v, 3, 7, 11, 15, m[s[6]], m[s[7]])
      g(v, 0, 5, 10, 15, m[s[8]], m[s[9]])
      g(v, 1, 6, 11, 12, m[s[10]], m[s[11]])
      g(v, 2, 7, 8, 13, m[s[12]], m[s[13]])
      g(v, 3, 4, 9, 14, m[s[14]], m[s[15]])
    }

    for (i in 0 until 8) {
      h[i] = h[i] xor v[i] xor v[i + 8]
    }
  }

  private fun g(v: IntArray, a: Int, b: Int, c: Int, d: Int, x: Int, y: Int) {
    v[a] = v[a] + v[b] + x
    v[d] = Integer.rotateRight(v[d] xor v[a], 16)
    v[c] = v[c] + v[d]
    v[b] = Integer.rotateRight(v[b] xor v[c], 12)
    v[a] = v[a] + v[b] + y
    v[d] = Integer.rotateRight(v[d] xor v[a], 8)
    v[c] = v[c] + v[d]
    v[b] = Integer.rotateRight(v[b] xor v[c], 7)
  }

  fun hmac(key: ByteArray, data: ByteArray): ByteArray {
    val k0 = if (key.size > 64) hash(key) else key
    val ipad = ByteArray(64 + data.size)
    val opad = ByteArray(64 + 32)
    for (i in 0 until 64) {
      val kb = if (i < k0.size) k0[i].toInt() and 0xFF else 0
      ipad[i] = (kb xor 0x36).toByte()
      opad[i] = (kb xor 0x5C).toByte()
    }
    System.arraycopy(data, 0, ipad, 64, data.size)
    val inner = hash(ipad)
    System.arraycopy(inner, 0, opad, 64, 32)
    return hash(opad)
  }

  fun hkdf(ck: ByteArray, ikm: ByteArray, outputs: Int): Array<ByteArray> {
    val temp = hmac(ck, ikm)
    val res = Array(outputs) { ByteArray(0) }
    var prev = ByteArray(0)
    for (i in 1..outputs) {
      val inp = ByteArray(prev.size + 1)
      System.arraycopy(prev, 0, inp, 0, prev.size)
      inp[prev.size] = i.toByte()
      prev = hmac(temp, inp)
      res[i - 1] = prev
    }
    return res
  }
}

internal object X25519 {
  private val P: BigInteger = BigInteger.ONE.shiftLeft(255).subtract(BigInteger.valueOf(19))
  private val P_MINUS_2: BigInteger = P.subtract(BigInteger.TWO)
  private val A24: BigInteger = BigInteger.valueOf(121665)
  private val BASEPOINT: ByteArray = ByteArray(32).apply { this[0] = 9 }
  private val rng = SecureRandom()

  fun generatePrivateKey(): ByteArray = ByteArray(32).also { rng.nextBytes(it) }

  fun publicFromPrivate(priv: ByteArray): ByteArray = scalarMult(priv, BASEPOINT)

  fun dh(priv: ByteArray, pub: ByteArray): ByteArray {
    val shared = scalarMult(priv, pub)
    var acc = 0
    for (b in shared) acc = acc or (b.toInt() and 0xFF)
    if (acc == 0) throw NoiseProtocolException("Invalid X25519 public key (all-zero shared secret)")
    return shared
  }

  fun scalarMult(scalarBytes: ByteArray, uBytes: ByteArray): ByteArray {
    if (scalarBytes.size != 32 || uBytes.size != 32) {
      throw NoiseProtocolException("X25519 keys must be 32 bytes")
    }
    val kBytes = scalarBytes.copyOf()
    kBytes[0] = (kBytes[0].toInt() and 248).toByte()
    kBytes[31] = ((kBytes[31].toInt() and 127) or 64).toByte()
    val k = decodeLittleEndian(kBytes)

    val uClean = uBytes.copyOf()
    uClean[31] = (uClean[31].toInt() and 127).toByte()
    val u = decodeLittleEndian(uClean).mod(P)

    val x1 = u
    var x2 = BigInteger.ONE
    var z2 = BigInteger.ZERO
    var x3 = u
    var z3 = BigInteger.ONE
    var swap = 0

    for (t in 254 downTo 0) {
      val kt = if (k.testBit(t)) 1 else 0
      swap = swap xor kt
      if (swap != 0) {
        val tx = x2; x2 = x3; x3 = tx
        val tz = z2; z2 = z3; z3 = tz
      }
      swap = kt

      val a = x2.add(z2).mod(P)
      val aa = a.multiply(a).mod(P)
      val b = x2.subtract(z2).mod(P)
      val bb = b.multiply(b).mod(P)
      val e = aa.subtract(bb).mod(P)
      val c = x3.add(z3).mod(P)
      val d = x3.subtract(z3).mod(P)
      val da = d.multiply(a).mod(P)
      val cb = c.multiply(b).mod(P)

      val daPlusCb = da.add(cb).mod(P)
      x3 = daPlusCb.multiply(daPlusCb).mod(P)
      val daMinusCb = da.subtract(cb).mod(P)
      z3 = x1.multiply(daMinusCb.multiply(daMinusCb).mod(P)).mod(P)
      x2 = aa.multiply(bb).mod(P)
      z2 = e.multiply(aa.add(A24.multiply(e)).mod(P)).mod(P)
    }

    if (swap != 0) {
      val tx = x2; x2 = x3; x3 = tx
      val tz = z2; z2 = z3; z3 = tz
    }

    val result = x2.multiply(z2.modPow(P_MINUS_2, P)).mod(P)
    return encodeLittleEndian32(result)
  }

  private fun decodeLittleEndian(bytes: ByteArray): BigInteger {
    val be = ByteArray(bytes.size)
    for (i in bytes.indices) be[bytes.size - 1 - i] = bytes[i]
    return BigInteger(1, be)
  }

  private fun encodeLittleEndian32(value: BigInteger): ByteArray {
    val be = value.toByteArray()
    val out = ByteArray(32)
    for (i in 0 until 32) {
      val srcIdx = be.size - 1 - i
      out[i] = if (srcIdx >= 0) be[srcIdx] else 0
    }
    return out
  }
}

internal object ChaCha20Poly1305 {
  private val POLY_P: BigInteger = BigInteger.ONE.shiftLeft(130).subtract(BigInteger.valueOf(5))
  private val MASK_128: BigInteger = BigInteger.ONE.shiftLeft(128).subtract(BigInteger.ONE)

  fun encrypt(key: ByteArray, nonce12: ByteArray, ad: ByteArray, plaintext: ByteArray): ByteArray {
    val polyKey = chacha20Block(key, 0, nonce12).copyOfRange(0, 32)
    val ciphertext = chacha20Xor(key, 1, nonce12, plaintext)
    val tag = poly1305Tag(polyKey, ad, ciphertext)
    val out = ByteArray(ciphertext.size + 16)
    System.arraycopy(ciphertext, 0, out, 0, ciphertext.size)
    System.arraycopy(tag, 0, out, ciphertext.size, 16)
    return out
  }

  fun decrypt(key: ByteArray, nonce12: ByteArray, ad: ByteArray, ciphertextWithTag: ByteArray): ByteArray {
    if (ciphertextWithTag.size < 16) throw NoiseProtocolException("Ciphertext shorter than Poly1305 tag")
    val ctLen = ciphertextWithTag.size - 16
    val ciphertext = ciphertextWithTag.copyOfRange(0, ctLen)
    val givenTag = ciphertextWithTag.copyOfRange(ctLen, ciphertextWithTag.size)

    val polyKey = chacha20Block(key, 0, nonce12).copyOfRange(0, 32)
    val expectedTag = poly1305Tag(polyKey, ad, ciphertext)

    var diff = 0
    for (i in 0 until 16) diff = diff or (givenTag[i].toInt() xor expectedTag[i].toInt())
    if (diff != 0) throw NoiseProtocolException("ChaCha20-Poly1305 integrity check failed")

    return chacha20Xor(key, 1, nonce12, ciphertext)
  }

  private fun chacha20Xor(key: ByteArray, initialCounter: Int, nonce12: ByteArray, input: ByteArray): ByteArray {
    val out = ByteArray(input.size)
    var counter = initialCounter
    var offset = 0
    while (offset < input.size) {
      val ks = chacha20Block(key, counter++, nonce12)
      val take = minOf(64, input.size - offset)
      for (i in 0 until take) {
        out[offset + i] = (input[offset + i].toInt() xor ks[i].toInt()).toByte()
      }
      offset += take
    }
    return out
  }

  private fun chacha20Block(key: ByteArray, counter: Int, nonce12: ByteArray): ByteArray {
    val state = IntArray(16)
    state[0] = 0x61707865
    state[1] = 0x3320646E
    state[2] = 0x79622D32
    state[3] = 0x6B206574
    val kb = ByteBuffer.wrap(key).order(ByteOrder.LITTLE_ENDIAN)
    for (i in 0 until 8) state[4 + i] = kb.getInt()
    state[12] = counter
    val nb = ByteBuffer.wrap(nonce12).order(ByteOrder.LITTLE_ENDIAN)
    for (i in 0 until 3) state[13 + i] = nb.getInt()

    val working = state.copyOf()
    for (i in 0 until 10) {
      qr(working, 0, 4, 8, 12)
      qr(working, 1, 5, 9, 13)
      qr(working, 2, 6, 10, 14)
      qr(working, 3, 7, 11, 15)
      qr(working, 0, 5, 10, 15)
      qr(working, 1, 6, 11, 12)
      qr(working, 2, 7, 8, 13)
      qr(working, 3, 4, 9, 14)
    }

    val out = ByteArray(64)
    val ob = ByteBuffer.wrap(out).order(ByteOrder.LITTLE_ENDIAN)
    for (i in 0 until 16) ob.putInt(working[i] + state[i])
    return out
  }

  private fun qr(s: IntArray, a: Int, b: Int, c: Int, d: Int) {
    s[a] += s[b]; s[d] = Integer.rotateLeft(s[d] xor s[a], 16)
    s[c] += s[d]; s[b] = Integer.rotateLeft(s[b] xor s[c], 12)
    s[a] += s[b]; s[d] = Integer.rotateLeft(s[d] xor s[a], 8)
    s[c] += s[d]; s[b] = Integer.rotateLeft(s[b] xor s[c], 7)
  }

  private fun poly1305Tag(otk32: ByteArray, ad: ByteArray, ct: ByteArray): ByteArray {
    val rBytes = otk32.copyOfRange(0, 16)
    rBytes[3] = (rBytes[3].toInt() and 15).toByte()
    rBytes[7] = (rBytes[7].toInt() and 15).toByte()
    rBytes[11] = (rBytes[11].toInt() and 15).toByte()
    rBytes[15] = (rBytes[15].toInt() and 15).toByte()
    rBytes[4] = (rBytes[4].toInt() and 252).toByte()
    rBytes[8] = (rBytes[8].toInt() and 252).toByte()
    rBytes[12] = (rBytes[12].toInt() and 252).toByte()

    val r = leToBigInt(rBytes, 0, 16)
    val s = leToBigInt(otk32, 16, 16)

    val padAd = (16 - (ad.size % 16)) % 16
    val padCt = (16 - (ct.size % 16)) % 16
    val macData = ByteArray(ad.size + padAd + ct.size + padCt + 16)
    var pos = 0
    System.arraycopy(ad, 0, macData, pos, ad.size); pos += ad.size + padAd
    System.arraycopy(ct, 0, macData, pos, ct.size); pos += ct.size + padCt
    val lenBuf = ByteBuffer.wrap(macData, pos, 16).order(ByteOrder.LITTLE_ENDIAN)
    lenBuf.putLong(ad.size.toLong())
    lenBuf.putLong(ct.size.toLong())

    var acc = BigInteger.ZERO
    var offset = 0
    while (offset < macData.size) {
      val len = minOf(16, macData.size - offset)
      val block = ByteArray(len + 1)
      System.arraycopy(macData, offset, block, 0, len)
      block[len] = 1
      val n = leToBigInt(block, 0, len + 1)
      acc = acc.add(n).multiply(r).mod(POLY_P)
      offset += len
    }

    val tagVal = acc.add(s).and(MASK_128)
    val be = tagVal.toByteArray()
    val out = ByteArray(16)
    for (i in 0 until 16) {
      val idx = be.size - 1 - i
      out[i] = if (idx >= 0) be[idx] else 0
    }
    return out
  }

  private fun leToBigInt(src: ByteArray, off: Int, len: Int): BigInteger {
    val be = ByteArray(len)
    for (i in 0 until len) be[len - 1 - i] = src[off + i]
    return BigInteger(1, be)
  }
}

class NoiseCipherState(key: ByteArray? = null) {
  private var k: ByteArray? = key?.copyOf()
  var nonce: Long = 0L
    private set

  fun hasKey(): Boolean = k != null

  private fun encodeNonce(n: Long): ByteArray {
    val out = ByteArray(12)
    ByteBuffer.wrap(out, 4, 8).order(ByteOrder.LITTLE_ENDIAN).putLong(n)
    return out
  }

  fun encryptWithAd(ad: ByteArray, plaintext: ByteArray): ByteArray {
    val key = k ?: return plaintext.copyOf()
    if (nonce == -1L) throw NoiseProtocolException("Noise nonce exhausted")
    val out = ChaCha20Poly1305.encrypt(key, encodeNonce(nonce), ad, plaintext)
    nonce += 1L
    return out
  }

  fun decryptWithAd(ad: ByteArray, ciphertext: ByteArray): ByteArray {
    val key = k ?: return ciphertext.copyOf()
    if (nonce == -1L) throw NoiseProtocolException("Noise nonce exhausted")
    val out = ChaCha20Poly1305.decrypt(key, encodeNonce(nonce), ad, ciphertext)
    nonce += 1L
    return out
  }

  fun rekey() {
    val key = k ?: throw NoiseProtocolException("Cannot rekey without active key")
    val zero32 = ByteArray(32)
    val maxNonce = encodeNonce(-1L) // 0xFFFFFFFFFFFFFFFF
    k = ChaCha20Poly1305.encrypt(key, maxNonce, ByteArray(0), zero32).copyOfRange(0, 32)
  }
}

class NoiseIKInitiator(
  private val sPriv: ByteArray,
  private val rsPub: ByteArray,
  prologue: ByteArray = PROLOGUE_SESSION,
  private val fixedEPriv: ByteArray? = null
) {
  private val sPub: ByteArray = X25519.publicFromPrivate(sPriv)
  private var ePriv: ByteArray? = null
  private var h: ByteArray
  private var ck: ByteArray
  private var cipher = NoiseCipherState(null)
  private var step = 0

  init {
    val name = "Noise_IK_25519_ChaChaPoly_BLAKE2s".toByteArray(Charsets.UTF_8)
    h = if (name.size <= 32) {
      ByteArray(32).also { System.arraycopy(name, 0, it, 0, name.size) }
    } else {
      Blake2s256.hash(name)
    }
    ck = h.copyOf()
    mixHash(prologue)
    mixHash(rsPub) // pre-message: <- s
  }

  private fun mixKey(ikm: ByteArray) {
    val out = Blake2s256.hkdf(ck, ikm, 2)
    ck = out[0]
    cipher = NoiseCipherState(out[1].copyOfRange(0, 32))
  }

  private fun mixHash(data: ByteArray) {
    val combined = ByteArray(h.size + data.size)
    System.arraycopy(h, 0, combined, 0, h.size)
    System.arraycopy(data, 0, combined, h.size, data.size)
    h = Blake2s256.hash(combined)
  }

  private fun encryptAndHash(plaintext: ByteArray): ByteArray {
    val c = cipher.encryptWithAd(h, plaintext)
    mixHash(c)
    return c
  }

  private fun decryptAndHash(ciphertext: ByteArray): ByteArray {
    val p = cipher.decryptWithAd(h, ciphertext)
    mixHash(ciphertext)
    return p
  }

  /** Produces Noise IK message 1: -> e, es, s, ss + encrypted payload */
  fun writeMessage1(payload: ByteArray): ByteArray {
    if (step != 0) throw NoiseProtocolException("writeMessage1 called out of order")
    val ep = fixedEPriv?.copyOf() ?: X25519.generatePrivateKey()
    ePriv = ep
    val ePub = X25519.publicFromPrivate(ep)
    mixHash(ePub)
    mixKey(X25519.dh(ep, rsPub))
    val encS = encryptAndHash(sPub)
    mixKey(X25519.dh(sPriv, rsPub))
    val encPayload = encryptAndHash(payload)

    step = 1
    val out = ByteArray(ePub.size + encS.size + encPayload.size)
    var pos = 0
    System.arraycopy(ePub, 0, out, pos, ePub.size); pos += ePub.size
    System.arraycopy(encS, 0, out, pos, encS.size); pos += encS.size
    System.arraycopy(encPayload, 0, out, pos, encPayload.size)
    return out
  }

  /** Consumes Noise IK message 2: <- e, ee, se + encrypted payload */
  fun readMessage2(message: ByteArray): ByteArray {
    if (step != 1) throw NoiseProtocolException("readMessage2 called out of order")
    if (message.size < 32) throw NoiseProtocolException("Short Noise IK response")
    val re = message.copyOfRange(0, 32)
    mixHash(re)
    mixKey(X25519.dh(ePriv!!, re))
    mixKey(X25519.dh(sPriv, re))
    val payload = decryptAndHash(message.copyOfRange(32, message.size))
    step = 2
    return payload
  }

  fun split(): Pair<NoiseCipherState, NoiseCipherState> {
    if (step != 2) throw NoiseProtocolException("Handshake incomplete")
    val keys = Blake2s256.hkdf(ck, ByteArray(0), 2)
    return NoiseCipherState(keys[0].copyOfRange(0, 32)) to NoiseCipherState(keys[1].copyOfRange(0, 32))
  }

  companion object {
    val PROLOGUE_SESSION: ByteArray = "sakura-securechannel/1\u0000session".toByteArray(Charsets.UTF_8)
  }
}

object SakuraFrames {
  const val VERSION: Byte = 0x01
  const val HEADER_SIZE = 8
  const val MAX_BODY = 65535
  const val MAX_CHUNK = 65535 - 16 - 2
  const val MAX_MESSAGE = 2 * 1024 * 1024
  const val MAX_FRAGMENTS = 64
  const val FLAG_MORE: Byte = 0x01

  const val FRAME_IK_INIT: Byte = 0x01
  const val FRAME_IK_RESP: Byte = 0x02
  const val FRAME_TRANSPORT: Byte = 0x20

  const val INNER_DATA: Byte = 0x01
  const val INNER_REKEY: Byte = 0x02
  const val INNER_CLOSE: Byte = 0x03
  const val INNER_PING: Byte = 0x04
  const val INNER_PONG: Byte = 0x05

  fun encodeFrame(ftype: Byte, body: ByteArray): ByteArray {
    if (body.size > MAX_BODY) throw NoiseProtocolException("Frame body > 65535")
    val out = ByteArray(HEADER_SIZE + body.size)
    out[0] = 0x53 // 'S'
    out[1] = 0x4B // 'K'
    out[2] = VERSION
    out[3] = ftype
    ByteBuffer.wrap(out, 4, 4).order(ByteOrder.BIG_ENDIAN).putInt(body.size)
    System.arraycopy(body, 0, out, HEADER_SIZE, body.size)
    return out
  }

  fun decodeFrame(data: ByteArray): Pair<Byte, ByteArray> {
    if (data.size < HEADER_SIZE) throw NoiseProtocolException("Frame too short")
    if (data[0] != 0x53.toByte() || data[1] != 0x4B.toByte() || data[2] != VERSION) {
      throw NoiseProtocolException("Not a securechannel/1 frame")
    }
    val ftype = data[3]
    val length = ByteBuffer.wrap(data, 4, 4).order(ByteOrder.BIG_ENDIAN).getInt()
    val body = data.copyOfRange(HEADER_SIZE, data.size)
    if (length != body.size || length > MAX_BODY || length < 0) {
      throw NoiseProtocolException("Frame length mismatch")
    }
    return ftype to body
  }

  fun encodeInner(inner: Byte, flags: Byte, data: ByteArray): ByteArray {
    val out = ByteArray(2 + data.size)
    out[0] = inner
    out[1] = flags
    System.arraycopy(data, 0, out, 2, data.size)
    return out
  }

  fun unb64u(text: String): ByteArray {
    val clean = text.trim().replace('-', '+').replace('_', '/')
    val padLen = (4 - (clean.length % 4)) % 4
    val padded = clean + "=".repeat(padLen)
    return decodeStandardBase64(padded)
  }

  fun b64u(data: ByteArray): String {
    return encodeStandardBase64(data)
      .replace('+', '-')
      .replace('/', '_')
      .trimEnd('=')
  }

  private val B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
  private val B64_INV = IntArray(128) { -1 }.apply {
    for (i in B64_ALPHABET.indices) this[B64_ALPHABET[i].code] = i
  }

  private fun encodeStandardBase64(data: ByteArray): String {
    val sb = StringBuilder(((data.size + 2) / 3) * 4)
    var i = 0
    while (i < data.size) {
      val b0 = data[i].toInt() and 0xFF
      val has1 = i + 1 < data.size
      val has2 = i + 2 < data.size
      val b1 = if (has1) data[i + 1].toInt() and 0xFF else 0
      val b2 = if (has2) data[i + 2].toInt() and 0xFF else 0
      sb.append(B64_ALPHABET[b0 ushr 2])
      sb.append(B64_ALPHABET[((b0 and 3) shl 4) or (b1 ushr 4)])
      sb.append(if (has1) B64_ALPHABET[((b1 and 15) shl 2) or (b2 ushr 6)] else '=')
      sb.append(if (has2) B64_ALPHABET[b2 and 63] else '=')
      i += 3
    }
    return sb.toString()
  }

  private fun decodeStandardBase64(s: String): ByteArray {
    val out = ArrayList<Byte>((s.length * 3) / 4)
    var buf = 0
    var bits = 0
    for (ch in s) {
      if (ch == '=' || ch.isWhitespace()) continue
      val code = ch.code
      val v = if (code < 128) B64_INV[code] else -1
      if (v < 0) continue
      buf = (buf shl 6) or v
      bits += 6
      if (bits >= 8) {
        bits -= 8
        out.add(((buf ushr bits) and 0xFF).toByte())
      }
    }
    return ByteArray(out.size) { out[it] }
  }
}

class SakuraSecureChannel(
  private val sendCipher: NoiseCipherState,
  private val recvCipher: NoiseCipherState,
  private val rekeyMessages: Int = 10000,
  private val rekeySeconds: Long = 3600L
) {
  private val sendLock = Any()
  private val recvLock = Any()
  private var sentSince = 0
  private var rekeyAtSec = System.currentTimeMillis() / 1000L
  private val parts = ArrayList<ByteArray>()
  private var partsSize = 0

  private fun sealInner(innerPlain: ByteArray): ByteArray =
    SakuraFrames.encodeFrame(
      SakuraFrames.FRAME_TRANSPORT,
      sendCipher.encryptWithAd(ByteArray(0), innerPlain)
    )

  private fun maybeRekey(): ByteArray? {
    val now = System.currentTimeMillis() / 1000L
    if (sentSince < rekeyMessages && now - rekeyAtSec < rekeySeconds) return null
    val frame = sealInner(SakuraFrames.encodeInner(SakuraFrames.INNER_REKEY, 0, ByteArray(0)))
    sendCipher.rekey()
    sentSince = 0
    rekeyAtSec = now
    return frame
  }

  fun sealText(text: String): List<ByteArray> = synchronized(sendLock) {
    val bytes = text.toByteArray(Charsets.UTF_8)
    if (bytes.size > SakuraFrames.MAX_MESSAGE) {
      throw NoiseProtocolException("Message exceeds 2 MiB")
    }
    val out = ArrayList<ByteArray>()
    if (bytes.isEmpty()) {
      maybeRekey()?.let { out.add(it) }
      out.add(sealInner(SakuraFrames.encodeInner(SakuraFrames.INNER_DATA, 0, ByteArray(0))))
      sentSince += 1
      return out
    }
    var offset = 0
    var frags = 0
    while (offset < bytes.size) {
      frags += 1
      if (frags > SakuraFrames.MAX_FRAGMENTS) throw NoiseProtocolException("Too many fragments")
      val end = minOf(offset + SakuraFrames.MAX_CHUNK, bytes.size)
      val flags: Byte = if (end < bytes.size) SakuraFrames.FLAG_MORE else 0
      maybeRekey()?.let { out.add(it) }
      out.add(
        sealInner(
          SakuraFrames.encodeInner(SakuraFrames.INNER_DATA, flags, bytes.copyOfRange(offset, end))
        )
      )
      sentSince += 1
      offset = end
    }
    out
  }

  fun pingFrame(payload: ByteArray = ByteArray(0)): ByteArray = synchronized(sendLock) {
    val p = if (payload.size > 32) payload.copyOfRange(0, 32) else payload
    sealInner(SakuraFrames.encodeInner(SakuraFrames.INNER_PING, 0, p))
  }

  fun pongFrame(payload: ByteArray): ByteArray = synchronized(sendLock) {
    sealInner(SakuraFrames.encodeInner(SakuraFrames.INNER_PONG, 0, payload))
  }

  fun closeFrame(code: Int, reason: String = ""): ByteArray = synchronized(sendLock) {
    val rb = reason.toByteArray(Charsets.UTF_8).let { if (it.size > 120) it.copyOfRange(0, 120) else it }
    val payload = ByteArray(2 + rb.size)
    payload[0] = ((code ushr 8) and 0xFF).toByte()
    payload[1] = (code and 0xFF).toByte()
    System.arraycopy(rb, 0, payload, 2, rb.size)
    sealInner(SakuraFrames.encodeInner(SakuraFrames.INNER_CLOSE, 0, payload))
  }

  data class OpenedInner(val type: Byte, val data: ByteArray)

  fun open(frame: ByteArray): List<OpenedInner> = synchronized(recvLock) {
    val (ftype, body) = SakuraFrames.decodeFrame(frame)
    if (ftype != SakuraFrames.FRAME_TRANSPORT) {
      throw NoiseProtocolException("Expected TRANSPORT frame")
    }
    val plain = recvCipher.decryptWithAd(ByteArray(0), body)
    if (plain.size < 2) throw NoiseProtocolException("Short inner header")
    val inner = plain[0]
    val flags = plain[1]
    val data = plain.copyOfRange(2, plain.size)

    if ((flags.toInt() and SakuraFrames.FLAG_MORE.toInt().inv()) != 0) {
      throw NoiseProtocolException("Unknown inner flags: $flags")
    }
    if (inner != SakuraFrames.INNER_DATA &&
      inner != SakuraFrames.INNER_REKEY &&
      inner != SakuraFrames.INNER_CLOSE &&
      inner != SakuraFrames.INNER_PING &&
      inner != SakuraFrames.INNER_PONG
    ) {
      throw NoiseProtocolException("Unknown inner type: $inner")
    }
    if (parts.isNotEmpty() &&
      inner != SakuraFrames.INNER_DATA &&
      inner != SakuraFrames.INNER_PING &&
      inner != SakuraFrames.INNER_PONG
    ) {
      throw NoiseProtocolException("Unexpected inner frame during fragmentation: $inner")
    }

    if (inner == SakuraFrames.INNER_REKEY) {
      recvCipher.rekey()
      return emptyList()
    }
    if (inner == SakuraFrames.INNER_DATA) {
      parts.add(data)
      partsSize += data.size
      if (partsSize > SakuraFrames.MAX_MESSAGE || parts.size > SakuraFrames.MAX_FRAGMENTS) {
        parts.clear()
        partsSize = 0
        throw NoiseProtocolException("Reassembled message exceeds limit")
      }
      if ((flags.toInt() and SakuraFrames.FLAG_MORE.toInt()) != 0) {
        return emptyList()
      }
      val full = ByteArray(partsSize)
      var pos = 0
      for (p in parts) {
        System.arraycopy(p, 0, full, pos, p.size)
        pos += p.size
      }
      parts.clear()
      partsSize = 0
      return listOf(OpenedInner(SakuraFrames.INNER_DATA, full))
    }
    listOf(OpenedInner(inner, data))
  }
}
