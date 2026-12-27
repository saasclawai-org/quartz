package com.quartz.wallet.wallet

import android.content.Context
import com.quartz.wallet.crypto.QuartzCrypto
import com.quartz.wallet.data.WalletStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * Software wallet — keys on the phone (EncryptedSharedPreferences, Android Keystore),
 * fully standalone: works with or without an ESP32.
 *
 * Node API: https://quartzchain.net (testnet)
 */
object SoftwareWallet {

    const val DEFAULT_NODE_URL = "https://quartzchain.net"
    const val FEE_SATS = 1_000L // node-enforced fee on /api/v1/send

    /** Runtime node URL. Defaults to quartzchain.net; the Settings screen
     *  can point the app at any node (e.g. your own Pi on the LAN).
     *  Persistence is handled by the app layer (MainActivity, prefs). */
    @Volatile
    var NODE_URL: String = DEFAULT_NODE_URL
        private set

    fun setNodeUrl(url: String) {
        var u = url.trim().trimEnd('/')
        if (u.isEmpty()) u = DEFAULT_NODE_URL
        if (!u.startsWith("http://") && !u.startsWith("https://")) u = "http://$u"
        NODE_URL = u
    }

    private val json = "application/json; charset=utf-8".toMediaType()
    private val http: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build()

    data class NewWallet(
        val words: List<String>,
        val privateKey: ByteArray,
        val publicKey: ByteArray,
        val address: String
    )

    /** Generate a brand-new wallet: 16 bytes entropy → 12 words → keys → address. */
    fun create(): NewWallet {
        val entropy = QuartzCrypto.generateEntropy()
        val words = QuartzCrypto.entropyToWords(entropy)
        val priv = QuartzCrypto.privkeyFromMnemonic(words)
        val pub = QuartzCrypto.publicKeyFromPrivate(priv)
        return NewWallet(words, priv, pub, QuartzCrypto.publicKeyToAddress(pub))
    }

    /** Restore from a 12-word phrase. Throws IllegalArgumentException on bad words/checksum. */
    fun restore(words: List<String>, legacy: Boolean = false): NewWallet {
        val normalized = words.map { it.trim().lowercase() }
        QuartzCrypto.wordsToEntropy(normalized) // validates words + checksum
        val priv = QuartzCrypto.privkeyFromMnemonic(normalized, legacy = legacy)
        val pub = QuartzCrypto.publicKeyFromPrivate(priv)
        return NewWallet(normalized, priv, pub, QuartzCrypto.publicKeyToAddress(pub))
    }

    /**
     * QIP-0003 recovery: derive BOTH standard and legacy-firmware candidates,
     * query the node for each, and prefer the one with on-chain history
     * (balance or tx count > 0). Falls back to the standard address when both
     * are empty. Suspends — call from a coroutine.
     */
    suspend fun restoreSmart(words: List<String>): NewWallet {
        val std = restore(words, legacy = false)
        val leg = restore(words, legacy = true)
        if (leg.address == std.address) return std
        val stdFunded = funded(std.address)
        val legFunded = funded(leg.address)
        return when {
            legFunded && !stdFunded -> leg
            else -> std
        }
    }

    private suspend fun funded(address: String): Boolean = withContext(Dispatchers.IO) {
        try {
            val req = Request.Builder().url("$NODE_URL/api/v1/address/$address").build()
            http.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@use false
                val j = JSONObject(resp.body!!.string())
                (j.optLong("balance_sats", 0) > 0) || (j.optLong("tx_count", 0) > 0)
            }
        } catch (_: Exception) { false }
    }

    fun save(context: Context, wallet: NewWallet) {
        WalletStore(context).saveSoftwareWallet(
            wallet.words.joinToString(" "),
            wallet.privateKey,
            wallet.publicKey,
            wallet.address
        )
    }

    fun load(context: Context): Triple<ByteArray, ByteArray, String>? { // priv, pub, address
        val store = WalletStore(context)
        val addr = store.getAddress() ?: return null
        val pub = store.getPublicKey() ?: return null
        val priv = store.getPrivateKey() ?: return null
        return Triple(priv, pub, addr)
    }

    fun wipe(context: Context) {
        WalletStore(context).deleteWallet()
    }

    // ------------------------------------------------------------------
    // Node API
    // ------------------------------------------------------------------

    data class BalanceInfo(val balanceSats: Long, val txCount: Int)

    suspend fun fetchBalance(address: String): Result<BalanceInfo> = withContext(Dispatchers.IO) {
        runCatching {
            val req = Request.Builder().url("$NODE_URL/api/v1/address/$address").build()
            http.newCall(req).execute().use { resp ->
                check(resp.isSuccessful) { "node returned HTTP ${resp.code}" }
                val body = JSONObject(resp.body!!.string())
                BalanceInfo(
                    balanceSats = body.optLong("balance_sats", 0L),
                    txCount = body.optJSONArray("transactions")?.length() ?: 0
                )
            }
        }
    }

    // ------------------------------------------------------------------
    // Mining stats (API-first Miner view — Norman's architecture call)
    // ------------------------------------------------------------------

    data class MinerStats(
        val blocksMined: Int,
        val rewardsQz: Double,
        val lastBlockHeight: Int?,
        val lastBlockTime: Long?,
        val chainHeight: Int,
        val liveHashrate: Int,
        val online: Boolean
    )

    /** GET /api/v1/miner/{address}/stats — on-chain mining stats by wallet address. */
    suspend fun fetchMinerStats(address: String): Result<MinerStats> = withContext(Dispatchers.IO) {
        runCatching {
            val req = Request.Builder().url("$NODE_URL/api/v1/miner/$address/stats").build()
            http.newCall(req).execute().use { resp ->
                check(resp.isSuccessful) { "node returned HTTP ${resp.code}" }
                val body = JSONObject(resp.body!!.string())
                val live = body.optJSONObject("live")
                MinerStats(
                    blocksMined = body.optInt("blocks_mined", 0),
                    rewardsQz = body.optDouble("rewards_total_qz", 0.0),
                    lastBlockHeight = if (body.isNull("last_block_height")) null else body.optInt("last_block_height"),
                    lastBlockTime = if (body.isNull("last_block_time")) null else body.optLong("last_block_time"),
                    chainHeight = body.optInt("chain_height", 0),
                    liveHashrate = live?.optInt("hashrate", 0) ?: 0,
                    online = live?.optBoolean("online", false) ?: false
                )
            }
        }
    }

    // ------------------------------------------------------------------
    // On-chain name registry (NAME:REGISTER messages)
    // ------------------------------------------------------------------

    /** address -> (label, timestamp). Latest registration per address wins. */
    private suspend fun fetchRegistry(): Result<Map<String, Pair<String, Long>>> =
        withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder().url("$NODE_URL/api/v1/messages").build()
                val body = http.newCall(req).execute().use { resp ->
                    check(resp.isSuccessful) { "node returned HTTP ${resp.code}" }
                    JSONObject(resp.body!!.string())
                }
                val map = HashMap<String, Pair<String, Long>>()
                val msgs = body.optJSONArray("messages") ?: return@runCatching map
                for (i in 0 until msgs.length()) {
                    val m = msgs.getJSONObject(i)
                    val text = m.optString("data_text", "")
                    val from = m.optString("from", "")
                    if (!text.startsWith("NAME:REGISTER") || from.isEmpty()) continue
                    var label = ""
                    text.split('|').forEach { part ->
                        val idx = part.indexOf(':')
                        if (idx > 0 && part.take(idx) == "LABEL") label = part.substring(idx + 1)
                    }
                    if (label.isEmpty()) continue
                    val ts = m.optLong("timestamp", 0L)
                    val prev = map[from]
                    if (prev == null || ts >= prev.second) map[from] = label to ts
                }
                map
            }
        }

    /** Resolve an address to its on-chain name (null if unnamed). */
    suspend fun fetchName(address: String): String? =
        fetchRegistry().getOrNull()?.get(address)?.first

    /**
     * Reverse lookup: label → address (case-insensitive).
     * Returns null when nothing matches; conflict=true when the label is
     * claimed by more than one address (caller should surface the address).
     */
    suspend fun resolveAddressForLabel(label: String): Pair<String, Boolean>? {
        val reg = fetchRegistry().getOrNull() ?: return null
        val want = label.trim().lowercase()
        var found: Map.Entry<String, Pair<String, Long>>? = null
        var conflict = false
        for (entry in reg.entries) {
            if (entry.value.first.lowercase() != want) continue
            val cur = found
            if (cur != null && cur.key != entry.key) conflict = true
            if (cur == null || entry.value.second >= cur.value.second) found = entry
        }
        return found?.let { it.key to conflict }
    }

    /**
     * Register a name for an address on-chain (message to name:registry).
     * On mainnet the node signature-verifies the sender, so only the
     * address owner can set its name; testnet accepts unsigned sends.
     */
    suspend fun registerName(
        fromAddress: String,
        label: String,
        kind: String = "wallet"
    ): Result<String> = withContext(Dispatchers.IO) {
        runCatching {
            require(label.isNotBlank()) { "Enter a name" }
            val text = "NAME:REGISTER|LABEL:${label.trim()}|KIND:$kind"
            check(text.length <= 160) { "Name too long" }
            val payload = JSONObject()
                .put("from", fromAddress)
                .put("to", "name:registry")
                .put("text", text)
            val req = Request.Builder().url("$NODE_URL/api/v1/messages/send")
                .post(payload.toString().toRequestBody(json))
                .build()
            http.newCall(req).execute().use { resp ->
                val bodyText = resp.body!!.string()
                val body = JSONObject(bodyText)
                check(resp.isSuccessful) { body.optString("error", "HTTP ${resp.code}") }
                body.optString("status", "queued")
            }
        }
    }

    /**
     * Send QZ. Signs the exact message the node reconstructs:
     *   "{from}{to}{amount_sats}" ASCII bytes, Ed25519.
     */
    suspend fun send(
        privateKey: ByteArray,
        fromAddress: String,
        toAddress: String,
        amountSats: Long
    ): Result<String> = withContext(Dispatchers.IO) {
        runCatching {
            require(amountSats > 0) { "Amount must be positive" }
            require(QuartzCrypto.isValidAddress(toAddress)) { "Recipient address is not a valid Quartz address" }
            val msg = "$fromAddress$toAddress$amountSats".toByteArray(Charsets.US_ASCII)
            val sig = QuartzCrypto.sign(privateKey, msg)
            val payload = JSONObject().apply {
                put("from", fromAddress)
                put("to", toAddress)
                put("amount", amountSats / 1e8)
                put("signature", sig.joinToString("") { "%02x".format(it) })
                put("public_key", QuartzCrypto.publicKeyFromPrivate(privateKey)
                    .joinToString("") { "%02x".format(it) })
                put("message", msg.joinToString("") { "%02x".format(it) })
            }
            val req = Request.Builder()
                .url("$NODE_URL/api/v1/send")
                .post(payload.toString().toRequestBody(json))
                .build()
            http.newCall(req).execute().use { resp ->
                val text = resp.body!!.string()
                val body = JSONObject(text)
                check(resp.isSuccessful) { body.optString("error", "HTTP ${resp.code}") }
                body.optString("txid", "broadcast")
            }
        }
    }

    /** Testnet faucet — drips to any address. */
    suspend fun faucet(address: String): Result<String> = withContext(Dispatchers.IO) {
        runCatching {
            val payload = JSONObject().put("address", address)
                .toString().toRequestBody(json)
            val req = Request.Builder().url("$NODE_URL/api/v1/faucet")
                .post(payload).build()
            http.newCall(req).execute().use { resp ->
                val text = resp.body!!.string()
                val body = JSONObject(text)
                check(resp.isSuccessful) { body.optString("error", "HTTP ${resp.code}") }
                body.optString("message", "ok")
            }
        }
    }
}
