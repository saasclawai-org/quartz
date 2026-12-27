package com.quartz.wallet.ui

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.core.content.ContextCompat
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.quartz.wallet.ble.MiningStats
import com.quartz.wallet.ble.QuartzBLEManager
import com.quartz.wallet.data.WalletStore
import com.quartz.wallet.wallet.SoftwareWallet
import com.quartz.wallet.crypto.QuartzCrypto
import com.quartz.wallet.ui.theme.*
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanIntentResult
import com.journeyapps.barcodescanner.ScanOptions
import com.quartz.wallet.util.PaymentUriParser
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.ui.text.AnnotatedString
import kotlinx.coroutines.launch

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun QuartzWalletApp() {
    val pagerState = rememberPagerState(pageCount = { 3 })
    val scope = rememberCoroutineScope()
    val context = androidx.compose.ui.platform.LocalContext.current
    val bleManager = remember { QuartzBLEManager(context) }

    var walletCreated by remember { mutableStateOf(false) }
    // Bumped when the wallet is deleted — forces WalletScreen to rebuild
    // from storage (shows onboarding again instead of stale state)
    var walletEpoch by remember { mutableIntStateOf(0) }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("🔮 ", fontSize = 20.sp)
                        Text("Quartz", fontWeight = FontWeight.Bold, color = QuartzAccent)
                    }
                },
                actions = {
                    Text("Testnet", fontSize = 12.sp, color = QuartzMuted, modifier = Modifier.padding(end = 16.dp))
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = QuartzBg
                )
            )
        },
        bottomBar = {
            NavigationBar(containerColor = QuartzSurface) {
                val tabs = listOf("Miner" to Icons.Default.Memory,
                                  "Wallet" to Icons.Default.AccountBalanceWallet,
                                  "Settings" to Icons.Default.Settings)
                tabs.forEachIndexed { index, (label, icon) ->
                    NavigationBarItem(
                        icon = { Icon(icon, contentDescription = label) },
                        label = { Text(label, fontSize = 11.sp) },
                        selected = pagerState.currentPage == index,
                        onClick = { scope.launch { pagerState.animateScrollToPage(index) } },
                        colors = NavigationBarItemDefaults.colors(
                            selectedIconColor = QuartzAccent,
                            selectedTextColor = QuartzAccent,
                            unselectedIconColor = QuartzMuted,
                            unselectedTextColor = QuartzMuted
                        )
                    )
                }
            }
        }
    ) { padding ->
        HorizontalPager(
            state = pagerState,
            modifier = Modifier.padding(padding)
        ) { page ->
            when (page) {
                0 -> MinerScreen(
                    bleManager = bleManager,
                    onWalletImported = {
                        walletCreated = true
                        walletEpoch++
                    }
                )
                1 -> key(walletEpoch) {
                    WalletScreen(
                        walletCreated = walletCreated,
                        onSetupMiner = {
                            scope.launch { pagerState.animateScrollToPage(0) }
                        },
                        // v0.2.40-ux: deleting from the Wallet tab must reset
                        // the app state exactly like deleting from Settings
                        onWalletDeleted = {
                            walletCreated = false
                            walletEpoch++
                        }
                    )
                }
                2 -> SettingsScreen(bleManager = bleManager, onWalletDeleted = {
                    walletCreated = false
                    walletEpoch++
                })
            }
        }
    }
}

@Composable
fun WalletScreen(
    walletCreated: Boolean = false,
    onSetupMiner: () -> Unit = {},
    onWalletDeleted: () -> Unit = {}
) {
    val context = androidx.compose.ui.platform.LocalContext.current
    val scope = rememberCoroutineScope()
    val clipboard = androidx.compose.ui.platform.LocalClipboardManager.current

    // v0.2.40-ux: one remembered store instance — the delete dialog calls
    // deleteWallet() on THIS instance so its prefs rebuild in place
    val store = remember { WalletStore(context) }
    var hasWallet by remember { mutableStateOf(store.hasWallet()) }
    var address by remember { mutableStateOf(store.getAddress()) }
    var balanceSats by remember { mutableStateOf<Long?>(null) }
    var txCount by remember { mutableStateOf(0) }
    var refreshing by remember { mutableStateOf(false) }
    var statusMsg by remember { mutableStateOf<String?>(null) }

    // Create flow
    var pendingWallet by remember { mutableStateOf<SoftwareWallet.NewWallet?>(null) }
    var backedUp by remember { mutableStateOf(false) }

    // Restore flow
    var showRestore by remember { mutableStateOf(false) }
    var restoreWords by remember { mutableStateOf(List(12) { "" }) }
    var restoreError by remember { mutableStateOf<String?>(null) }

    var showReceive by remember { mutableStateOf(false) }
    var showSend by remember { mutableStateOf(false) }
    var fauceting by remember { mutableStateOf(false) }
    var showDelete by remember { mutableStateOf(false) }

    /* v0.2.40-ux (audit F4): watch-only = address stored but keys not on
     * the phone. Every address display is labelled so the miner's address
     * is never mistaken for a phone wallet. Re-derived when address
     * changes (create/restore/import/delete all change it). */
    val phoneKeysLoaded = remember(address) { SoftwareWallet.load(context) != null }
    val watchOnly = address != null && !phoneKeysLoaded

    // On-chain name registry
    var myName by remember { mutableStateOf<String?>(null) }
    var showNameDialog by remember { mutableStateOf(false) }

    // BLE provisioning may have created a wallet — re-check when told so
    LaunchedEffect(walletCreated) {
        val fresh = WalletStore(context)
        if (fresh.hasWallet()) {
            hasWallet = true
            address = fresh.getAddress()
        }
    }

    fun refreshBalance() {
        val addr = address ?: return
        refreshing = true
        scope.launch {
            SoftwareWallet.fetchBalance(addr).onSuccess {
                balanceSats = it.balanceSats
                txCount = it.txCount
            }.onFailure { statusMsg = it.message }
            refreshing = false
        }
    }

    LaunchedEffect(address) { if (address != null) refreshBalance() }

    LaunchedEffect(address) {
        address?.let { myName = SoftwareWallet.fetchName(it) }
    }

    val pending = pendingWallet
    when {
        // ── Seed reveal (create flow, step 2) ──────────────────────
        pending != null -> SeedRevealScreen(
            words = pending.words,
            backedUp = backedUp,
            onChecked = { backedUp = it },
            onConfirm = {
                SoftwareWallet.save(context, pending)
                pendingWallet = null
                backedUp = false
                hasWallet = true
                address = pending.address
            }
        )

        // ── Onboarding ─────────────────────────────────────────────
        !hasWallet -> Column(
            modifier = Modifier.fillMaxSize().padding(24.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center
        ) {
            Text("📡", fontSize = 64.sp)
            Spacer(Modifier.height(24.dp))
            Text("No wallet yet", fontSize = 24.sp, fontWeight = FontWeight.Bold)
            Text("Your Quartz miner creates your wallet when you set it up — one seed for mining and spending",
                color = QuartzMuted, fontSize = 15.sp, textAlign = TextAlign.Center,
                modifier = Modifier.padding(top = 8.dp, bottom = 32.dp))
            Button(
                onClick = onSetupMiner,
                modifier = Modifier.fillMaxWidth().height(52.dp),
                colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
            ) { Text("📡 Set Up Your Miner", color = QuartzBg, fontWeight = FontWeight.Bold) }
            Spacer(Modifier.height(12.dp))
            OutlinedButton(
                onClick = { showRestore = true },
                modifier = Modifier.fillMaxWidth().height(52.dp)
            ) { Text("🗝 Restore from Paper Backup") }
            Spacer(Modifier.height(12.dp))
            OutlinedButton(
                onClick = { pendingWallet = SoftwareWallet.create() },
                modifier = Modifier.fillMaxWidth().height(52.dp)
            ) { Text("Continue Without a Miner") }
        }

        // ── Wallet view ────────────────────────────────────────────
        else -> Column(
            modifier = Modifier.fillMaxSize().padding(20.dp)
                .verticalScroll(rememberScrollState())
        ) {
            Card(
                modifier = Modifier.fillMaxWidth(),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(modifier = Modifier.padding(24.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("Total Balance", color = QuartzMuted, fontSize = 14.sp,
                            modifier = Modifier.weight(1f))
                        if (refreshing) {
                            CircularProgressIndicator(
                                modifier = Modifier.size(16.dp),
                                strokeWidth = 2.dp, color = QuartzAccent
                            )
                        } else {
                            TextButton(onClick = { refreshBalance() }) {
                                Text("↻", color = QuartzMuted, fontSize = 18.sp)
                            }
                        }
                    }
                    Row(verticalAlignment = Alignment.Bottom) {
                        Text(
                            balanceSats?.let { formatQz(it) } ?: "…",
                            fontSize = 40.sp, fontWeight = FontWeight.ExtraBold
                        )
                        Text(" QZ", color = QuartzAccent, fontSize = 20.sp,
                            fontWeight = FontWeight.SemiBold,
                            modifier = Modifier.padding(start = 4.dp, bottom = 4.dp))
                    }
                    Spacer(Modifier.height(16.dp))
                    Surface(color = QuartzBg, shape = MaterialTheme.shapes.medium) {
                        Row(
                            modifier = Modifier.padding(horizontal = 14.dp, vertical = 10.dp)
                                .fillMaxWidth(),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(
                                address ?: "",
                                color = QuartzMuted, fontSize = 12.sp,
                                fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                                modifier = Modifier.weight(1f)
                            )
                            Text("📋", color = QuartzAccent)
                        }
                    }
                    if (watchOnly) {
                        Spacer(Modifier.height(6.dp))
                        Text(
                            "watch-only (keys on miner)",
                            color = QuartzOrange, fontSize = 12.sp
                        )
                    }
                    myName?.let {
                        Spacer(Modifier.height(8.dp))
                        Text(
                            "🏷 $it",
                            color = QuartzAccent, fontSize = 13.sp,
                            fontWeight = FontWeight.SemiBold
                        )
                    }
                }
            }

            statusMsg?.let {
                Spacer(Modifier.height(8.dp))
                Text(it, color = QuartzOrange, fontSize = 13.sp, textAlign = TextAlign.Center,
                    modifier = Modifier.fillMaxWidth())
            }

            // Zero balance — offer the testnet faucet prominently
            if (balanceSats == 0L && !refreshing) {
                Spacer(Modifier.height(16.dp))
                Card(
                    colors = CardDefaults.cardColors(containerColor = QuartzCard),
                    shape = MaterialTheme.shapes.large
                ) {
                    Column(
                        modifier = Modifier.fillMaxWidth().padding(20.dp),
                        horizontalAlignment = Alignment.CenterHorizontally
                    ) {
                        Text("🚰", fontSize = 32.sp)
                        Spacer(Modifier.height(6.dp))
                        Text(
                            "This wallet is new — it has no testnet QZ yet.",
                            fontSize = 14.sp, textAlign = TextAlign.Center
                        )
                        Text(
                            "Use the faucet to get 100 test QZ.",
                            fontSize = 13.sp, color = QuartzMuted, textAlign = TextAlign.Center
                        )
                        Spacer(Modifier.height(12.dp))
                        Button(
                            onClick = {
                                val addr = address ?: return@Button
                                fauceting = true
                                scope.launch {
                                    SoftwareWallet.faucet(addr)
                                        .onSuccess {
                                            statusMsg = "🚰 Faucet sent 100 QZ — refreshing in ~35s"
                                            android.widget.Toast.makeText(
                                                context, "Faucet sent — confirm in ~35s", android.widget.Toast.LENGTH_SHORT
                                            ).show()
                                        }
                                        .onFailure { statusMsg = "Faucet: ${it.message}" }
                                    fauceting = false
                                    refreshing = true
                                    kotlinx.coroutines.delay(40_000)
                                    SoftwareWallet.fetchBalance(addr).onSuccess {
                                        balanceSats = it.balanceSats
                                        txCount = it.txCount
                                    }
                                    refreshing = false
                                }
                            },
                            enabled = !fauceting,
                            modifier = Modifier.fillMaxWidth().height(48.dp),
                            colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                        ) {
                            Text(
                                if (fauceting) "Requesting…" else "Get 100 Test QZ",
                                color = QuartzBg, fontWeight = FontWeight.Bold
                            )
                        }
                    }
                }
            }

            Spacer(Modifier.height(20.dp))

            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                Button(
                    onClick = { showReceive = true },
                    modifier = Modifier.weight(1f).height(56.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = QuartzCard),
                    shape = MaterialTheme.shapes.medium
                ) {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Text("📥", fontSize = 20.sp)
                        Text("Receive", fontSize = 13.sp)
                    }
                }
                Button(
                    onClick = { showSend = true },
                    modifier = Modifier.weight(1f).height(56.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = QuartzCard),
                    shape = MaterialTheme.shapes.medium
                ) {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Text("📤", fontSize = 20.sp)
                        Text("Send", fontSize = 13.sp)
                    }
                }
            }

            OutlinedButton(
                onClick = { showNameDialog = true },
                modifier = Modifier.fillMaxWidth().padding(top = 12.dp).height(44.dp)
            ) {
                Text(if (myName == null) "🏷 Set On-Chain Name" else "🏷 Rename Wallet", fontSize = 13.sp)
            }

            Spacer(Modifier.height(24.dp))

            Text("Transactions", fontSize = 16.sp, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.height(12.dp))
            Column(
                modifier = Modifier.fillMaxWidth(),
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                Text("📋", fontSize = 48.sp, modifier = Modifier.alpha(0.3f))
                Text(
                    if (txCount > 0) "$txCount transaction${if (txCount == 1) "" else "s"} on-chain" else "No transactions yet",
                    color = QuartzMuted, fontSize = 14.sp
                )
            }

            Spacer(Modifier.height(28.dp))
            // v0.2.40-ux (audit F7): Delete Wallet was buried at the bottom of
            // Settings — surface it on the wallet screen too. Same confirm
            // dialog, same store guard, same behavior.
            OutlinedButton(
                onClick = { showDelete = true },
                modifier = Modifier.fillMaxWidth().height(48.dp)
            ) { Text("🗑 Delete Wallet", color = QuartzOrange) }
        }
    }

    // ── Restore dialog ────────────────────────────────────────────
    if (showRestore) {
        AlertDialog(
            onDismissRequest = { showRestore = false; restoreError = null },
            title = { Text("🗝 Restore Wallet") },
            text = {
                Column(modifier = Modifier.verticalScroll(rememberScrollState())) {
                    Text("Enter your 12-word seed phrase",
                        fontSize = 13.sp, color = QuartzMuted,
                        modifier = Modifier.padding(bottom = 12.dp))
                    for (row in 0 until 4) {
                        Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            for (col in 0 until 3) {
                                val i = row * 3 + col
                                OutlinedTextField(
                                    value = restoreWords[i],
                                    onValueChange = { v -> restoreWords = restoreWords.toMutableList().also { it[i] = v.trim().lowercase() } },
                                    label = { Text("${i + 1}", fontSize = 10.sp) },
                                    textStyle = androidx.compose.ui.text.TextStyle(fontSize = 13.sp),
                                    modifier = Modifier.weight(1f),
                                    singleLine = true,
                                    // 2026-12-27 audit (MEDIUM-5): typed seed words — no autocorrect,
                                    // no suggestions/spell-check flags (a fixing keyboard rewrites words)
                                    keyboardOptions = androidx.compose.foundation.text.KeyboardOptions(
                                        autoCorrect = false
                                    )
                                )
                            }
                        }
                        Spacer(Modifier.height(6.dp))
                    }
                    restoreError?.let {
                        Spacer(Modifier.height(6.dp))
                        Text(it, color = QuartzOrange, fontSize = 13.sp)
                    }
                }
            },
            confirmButton = {
                Button(
                    onClick = {
                        restoreError = null
                        try {
                            val wallet = SoftwareWallet.restore(restoreWords)
                            SoftwareWallet.save(context, wallet)
                            hasWallet = true
                            address = wallet.address
                            showRestore = false
                        } catch (e: IllegalArgumentException) {
                            restoreError = e.message
                        } catch (e: Exception) {
                            // v0.2.9: keystore/prefs failures must surface, not crash
                            restoreError = "Restore failed: ${e.message ?: e.javaClass.simpleName}"
                        }
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                ) { Text("Restore", color = QuartzBg) }
            },
            dismissButton = {
                TextButton(onClick = { showRestore = false; restoreError = null }) { Text("Cancel") }
            }
        )
    }

    // ── Receive dialog ────────────────────────────────────────────
    if (showReceive && address != null) {
        AlertDialog(
            onDismissRequest = { showReceive = false },
            title = { Text("📥 Receive QZ") },
            text = {
                Column {
                    Text(
                        if (watchOnly) "Your address — watch-only (keys on miner):" else "Your address:",
                        fontSize = 13.sp, color = QuartzMuted
                    )
                    Spacer(Modifier.height(6.dp))
                    Surface(color = QuartzBg, shape = MaterialTheme.shapes.medium) {
                        Text(
                            address!!,
                            fontSize = 13.sp,
                            fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                            modifier = Modifier.padding(12.dp)
                        )
                    }
                    Spacer(Modifier.height(12.dp))
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Button(onClick = {
                            clipboard.setText(AnnotatedString(address!!))
                            android.widget.Toast.makeText(context, "Address copied", android.widget.Toast.LENGTH_SHORT).show()
                        }, modifier = Modifier.weight(1f)) { Text("📋 Copy") }
                        OutlinedButton(onClick = {
                            scope.launch {
                                SoftwareWallet.faucet(address!!).onSuccess {
                                    statusMsg = "🚰 Faucet: $it"
                                    android.widget.Toast.makeText(context, "Faucet sent — refresh in ~30s", android.widget.Toast.LENGTH_SHORT).show()
                                    refreshBalance()
                                }.onFailure { statusMsg = "Faucet: ${it.message}" }
                            }
                        }, modifier = Modifier.weight(1f)) { Text("🚰 Testnet Faucet") }
                    }
                }
            },
            confirmButton = { TextButton(onClick = { showReceive = false }) { Text("Close") } }
        )
    }

    // ── Send dialog ───────────────────────────────────────────────────────
    if (showSend) {
        SendDialog(
            address = address ?: "",
            balanceSats = balanceSats ?: 0,
            onDismiss = { showSend = false },
            onSent = { msg -> showSend = false; statusMsg = msg; refreshBalance() }
        )
    }

    // ── On-chain name dialog ────────────────────────────────────────
    if (showNameDialog && address != null) {
        NameDialog(
            address = address!!,
            initial = myName,
            onDismiss = { showNameDialog = false },
            onRegistered = { label ->
                myName = label
                showNameDialog = false
                statusMsg = "🏷 Name registered — confirming in ~30s"
            }
        )
    }

    // ── Delete wallet confirm — identical dialog to the Settings entry ──
    if (showDelete) {
        DeleteWalletDialog(
            store = store,
            onDismiss = { showDelete = false },
            onDeleted = {
                showDelete = false
                hasWallet = false
                address = null
                onWalletDeleted()
            }
        )
    }
}

@Composable
private fun SeedRevealScreen(
    words: List<String>,
    backedUp: Boolean,
    onChecked: (Boolean) -> Unit,
    onConfirm: () -> Unit
) {
    Column(
        modifier = Modifier.fillMaxSize().padding(24.dp).verticalScroll(rememberScrollState())
    ) {
        Text("🔮", fontSize = 48.sp)
        Spacer(Modifier.height(8.dp))
        Text("Your Seed Phrase", fontSize = 22.sp, fontWeight = FontWeight.Bold)
        Text("Write these 12 words down on paper. They are the ONLY way to recover your wallet.",
            color = QuartzOrange, fontSize = 14.sp,
            modifier = Modifier.padding(top = 8.dp, bottom = 4.dp))
        Text("Never share them. Never screenshot them.",
            color = QuartzMuted, fontSize = 13.sp,
            modifier = Modifier.padding(bottom = 20.dp))

        for (row in 0 until 4) {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (col in 0 until 3) {
                    val i = row * 3 + col
                    Surface(
                        color = QuartzCard,
                        shape = MaterialTheme.shapes.medium,
                        modifier = Modifier.weight(1f)
                    ) {
                        Row(
                            modifier = Modifier.padding(10.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text("${i + 1}. ", color = QuartzMuted, fontSize = 12.sp)
                            Text(words[i], fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
                        }
                    }
                }
            }
            Spacer(Modifier.height(8.dp))
        }

        Spacer(Modifier.height(16.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            Checkbox(checked = backedUp, onCheckedChange = onChecked)
            Text("I have written down my seed phrase", fontSize = 14.sp)
        }
        Spacer(Modifier.height(8.dp))
        Button(
            onClick = onConfirm,
            enabled = backedUp,
            modifier = Modifier.fillMaxWidth().height(52.dp),
            colors = ButtonDefaults.buttonColors(
                containerColor = QuartzAccent,
                disabledContainerColor = QuartzCard
            )
        ) { Text("Confirm & Open Wallet", color = QuartzBg, fontWeight = FontWeight.Bold) }
    }
}

@Composable
private fun NameDialog(
    address: String,
    initial: String?,
    onDismiss: () -> Unit,
    onRegistered: (String) -> Unit
) {
    val scope = rememberCoroutineScope()
    var label by remember { mutableStateOf(initial ?: "") }
    var kind by remember { mutableStateOf("wallet") }
    var kindMenu by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    val kinds = listOf("wallet", "miner", "sensor", "station", "dev", "exchange", "other")

    AlertDialog(
        onDismissRequest = { if (!busy) onDismiss() },
        title = { Text("🏷 On-Chain Name") },
        text = {
            Column {
                Text(
                    "Your name lives on-chain, registered by your address. " +
                    "On mainnet only the address owner can set it. A rename replaces the old name.",
                    fontSize = 13.sp, color = QuartzMuted,
                    modifier = Modifier.padding(bottom = 12.dp)
                )
                OutlinedTextField(
                    value = label,
                    onValueChange = { label = it },
                    label = { Text("Name") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth()
                )
                Spacer(Modifier.height(8.dp))
                Box {
                    OutlinedButton(onClick = { kindMenu = true }) {
                        Text("Kind: $kind", fontSize = 13.sp)
                    }
                    DropdownMenu(expanded = kindMenu, onDismissRequest = { kindMenu = false }) {
                        kinds.forEach { k ->
                            DropdownMenuItem(
                                text = { Text(k) },
                                onClick = { kind = k; kindMenu = false }
                            )
                        }
                    }
                }
                error?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, color = QuartzOrange, fontSize = 13.sp)
                }
            }
        },
        confirmButton = {
            Button(
                onClick = {
                    error = null
                    if (label.isBlank()) { error = "Enter a name"; return@Button }
                    busy = true
                    val finalLabel = label.trim()
                    scope.launch {
                        SoftwareWallet.registerName(address, finalLabel, kind)
                            .onSuccess { onRegistered(finalLabel) }
                            .onFailure {
                                error = it.message ?: it.toString()
                                busy = false
                            }
                    }
                },
                enabled = !busy,
                colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
            ) { Text(if (busy) "Registering…" else "Register", color = QuartzBg) }
        },
        dismissButton = {
            TextButton(onClick = { if (!busy) onDismiss() }) { Text("Cancel") }
        }
    )
}

@Composable
private fun SendDialog(
    address: String,
    balanceSats: Long,
    onDismiss: () -> Unit,
    onSent: (String) -> Unit
) {
    val context = androidx.compose.ui.platform.LocalContext.current
    val scope = rememberCoroutineScope()
    var toAddress by remember { mutableStateOf("") }
    var amount by remember { mutableStateOf("") }
    var error by remember { mutableStateOf<String?>(null) }
    var sending by remember { mutableStateOf(false) }
    var resolvedHint by remember { mutableStateOf<String?>(null) }

    // ── QR scan: recipient address or quartz: payment URI ──
    val scanLauncher = rememberLauncherForActivityResult(ScanContract()) { result: ScanIntentResult ->
        val contents = result.contents ?: return@rememberLauncherForActivityResult  // user cancelled
        when (val p = PaymentUriParser.parse(contents)) {
            null -> error = "QR is not a Quartz address or payment request"
            else -> {
                toAddress = p.address
                p.amountQz?.let { amount = formatScannedAmount(it) }
                error = null
            }
        }
    }
    val scanPermLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) scanLauncher.launch(scanOptions())
        else error = "Camera permission required to scan QR"
    }

    // Live on-chain name resolution while typing a recipient that isn't an address
    LaunchedEffect(toAddress) {
        val t = toAddress.trim()
        resolvedHint = when {
            t.isEmpty() || QuartzCrypto.isValidAddress(t) -> null
            else -> SoftwareWallet.resolveAddressForLabel(t)?.first
        }
    }

    val keys = remember(address) { SoftwareWallet.load(context) }
    val watchOnly = keys == null

    // ── PIN gate: sends require wallet PIN (set on first send) ──
    val pinStore = remember { WalletStore(context) }
    var pinGate by remember { mutableStateOf<WalletPinMode?>(null) }

    // v2026-09-02: one pending send at a time — a second send before the
    // previous tx confirms double-spends the same UTXO and the whole block
    // gets rejected (nothing confirms). Mirrors the web wallet guard; the
    // node also refuses these with 409 since 2026-09-02.
    val pendingSendUntil = remember { mutableStateOf(0L) }

    val doSend: () -> Unit = {
        sending = true
        scope.launch {
            try {
                if (System.currentTimeMillis() < pendingSendUntil.value) {
                    error = "⏳ Previous send is still confirming (~" +
                        ((pendingSendUntil.value - System.currentTimeMillis() + 999) / 1000) +
                        "s) — wait for the next block"
                    sending = false
                    return@launch
                }
                val keysLocal = keys
                if (keysLocal == null) {
                    error = "Wallet keys not loaded — re-import your seed"
                    sending = false
                    return@launch
                }
                val (priv, _, from) = keysLocal
                if (priv.isEmpty()) {
                    error = "Private key is empty — re-import your seed"
                    sending = false
                    return@launch
                }
                val amt = amount.toDoubleOrNull()
                val sats = amt?.let { (it * 1e8).toLong() } ?: 0
                // Resolve recipient: raw address, or on-chain name lookup
                var target = toAddress.trim()
                if (!QuartzCrypto.isValidAddress(target)) {
                    val hit = SoftwareWallet.resolveAddressForLabel(target)
                    if (hit == null) {
                        error = "Invalid address (no on-chain name matches \"$target\")"
                        sending = false
                        return@launch
                    }
                    if (hit.second) {
                        error = "Name \"$target\" is claimed by multiple addresses — use the full address"
                        sending = false
                        return@launch
                    }
                    target = hit.first
                }
                SoftwareWallet.send(priv, from, target, sats)
                    .onSuccess {
                        pendingSendUntil.value = System.currentTimeMillis() + 40_000L
                        onSent("✅ Sent $amount QZ — txid $it\nConfirms in ~30s — further sends unlock after confirmation")
                    }
                    .onFailure { e ->
                        error = e.message ?: e.toString()
                        sending = false
                        android.widget.Toast.makeText(context, "Send failed: ${e.message ?: e.toString()}", android.widget.Toast.LENGTH_LONG).show()
                    }
            } catch (ce: Exception) {
                error = ce.message ?: ce.toString()
                sending = false
                android.widget.Toast.makeText(context, "Send crashed: ${ce.message ?: ce.toString()}", android.widget.Toast.LENGTH_LONG).show()
            }
        }
    }

    AlertDialog(
        onDismissRequest = { if (!sending) onDismiss() },
        title = { Text("📤 Send QZ") },
        text = {
            Column {
                if (watchOnly) {
                    Text("This is a hardware (ESP32) wallet — sending requires the device. Keys are not on this phone.",
                        color = QuartzOrange, fontSize = 14.sp)
                } else {
                    OutlinedTextField(
                        value = toAddress,
                        onValueChange = { toAddress = it.trim() },
                        label = { Text("Recipient address or name") },
                        textStyle = androidx.compose.ui.text.TextStyle(fontSize = 13.sp),
                        trailingIcon = {
                            IconButton(onClick = {
                                if (ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA)
                                    == PackageManager.PERMISSION_GRANTED) {
                                    scanLauncher.launch(scanOptions())
                                } else {
                                    scanPermLauncher.launch(Manifest.permission.CAMERA)
                                }
                            }) {
                                Icon(Icons.Filled.QrCodeScanner, contentDescription = "Scan QR")
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true
                    )
                    resolvedHint?.let {
                        Spacer(Modifier.height(4.dp))
                        Text(
                            "→ $it",
                            fontSize = 11.sp, color = QuartzAccent,
                            fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace
                        )
                    }
                    Spacer(Modifier.height(8.dp))
                    OutlinedTextField(
                        value = amount,
                        onValueChange = { amount = it },
                        label = { Text("Amount (QZ)") },
                        keyboardOptions = androidx.compose.foundation.text.KeyboardOptions(
                            keyboardType = androidx.compose.ui.text.input.KeyboardType.Decimal
                        ),
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true
                    )
                    Spacer(Modifier.height(8.dp))
                    Text(
                        "Available: ${formatQz(balanceSats)} QZ · fee 0.00001 QZ",
                        fontSize = 12.sp, color = QuartzMuted
                    )
                    error?.let {
                        Spacer(Modifier.height(6.dp))
                        Text(it, color = QuartzOrange, fontSize = 13.sp)
                    }
                }
            }
        },
        confirmButton = {
            if (!watchOnly) {
                Button(
                    onClick = {
                        error = null
                        val amt = amount.toDoubleOrNull()
                        val sats = amt?.let { (it * 1e8).toLong() } ?: 0
                        when {
                            sats <= 0 -> error = "Enter a valid amount"
                            toAddress.isEmpty() -> error = "Enter a recipient address"
                            sats + SoftwareWallet.FEE_SATS > balanceSats ->
                                error = "Insufficient balance (need amount + fee)"
                            else -> {
                                // PIN gate before any send: verify existing PIN
                                // or set one on first use, then dispatch
                                pinGate = if (pinStore.hasPin()) WalletPinMode.VERIFY
                                          else WalletPinMode.SET
                            }
                        }
                    },
                    enabled = !sending,
                    colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                ) { Text(if (sending) "Sending…" else "Send", color = QuartzBg) }
            }
        },
        dismissButton = {
            TextButton(onClick = { if (!sending) onDismiss() }) { Text("Cancel") }
        }
    )

    // PIN gate dialog — rendered on top of the send dialog
    pinGate?.let { mode ->
        WalletPinDialog(
            mode = mode,
            onDone = { pinGate = null; doSend() },
            onDismiss = { pinGate = null }
        )
    }
}

private fun formatQz(sats: Long): String {
    val qz = sats / 1e8
    val s = String.format(java.util.Locale.US, if (qz == Math.floor(qz) && qz < 1e9) "%.0f" else "%.8f", qz)
    return s.trimEnd('0').trimEnd('.')
}

/** ZXing scanner config for the Send dialog (mirrors the seed-provisioning scan). */
private fun scanOptions(): ScanOptions = ScanOptions().apply {
    setDesiredBarcodeFormats(ScanOptions.QR_CODE)
    setPrompt("Scan a Quartz address or payment QR")
    setBeepEnabled(true)
    setOrientationLocked(false)
    setTimeout(30000L)
}

/** 5.0 → "5", 0.50000000 → "0.5" — prefill the amount field without trailing zeros. */
private fun formatScannedAmount(qz: Double): String =
    String.format(java.util.Locale.US, "%.8f", qz).trimEnd('0').trimEnd('.')
@Composable
fun MinerScreen(bleManager: QuartzBLEManager, onWalletImported: () -> Unit = {}) {
    // v0.2.31: miner-led wallet setup — never silently replace a different phone wallet
    var conflictWallet by remember { mutableStateOf<SoftwareWallet.NewWallet?>(null) }
    val conflictCtx = androidx.compose.ui.platform.LocalContext.current
    conflictWallet?.let { newW ->
        androidx.compose.material3.AlertDialog(
            onDismissRequest = { conflictWallet = null },
            title = { Text("Replace phone wallet?") },
            text = { Text("This phone already has a different wallet. Replace it with this miner's wallet (${newW.address.take(12)}…)? The current wallet is only recoverable from its own 12 words.") },
            confirmButton = {
                androidx.compose.material3.TextButton(onClick = {
                    SoftwareWallet.save(conflictCtx, newW)
                    conflictWallet = null
                    onWalletImported()
                }) { Text("Replace", color = QuartzAccent, fontWeight = FontWeight.Bold) }
            },
            dismissButton = {
                androidx.compose.material3.TextButton(onClick = { conflictWallet = null }) {
                    Text("Keep Current")
                }
            }
        )
    }
    var isScanning by remember { mutableStateOf(false) }
    var isConnected by remember { mutableStateOf(false) }
    var stats by remember { mutableStateOf<MiningStats?>(null) }
    var walletAddress by remember { mutableStateOf("") }
    var statusMsg by remember { mutableStateOf("") }

    /* v0.2.33: remember{} is load-bearing here. Bare mutableStateOf in
     * composition re-creates the state on every recomposition, so the BLE
     * callbacks kept writing to orphaned first-composition copies while
     * the UI read fresh nulls — the seed card could NEVER render, no
     * matter what the firmware served (masked since v0.2.23). */
    // v0.2.23: BT onboarding — unconfirmed miners show their seed right here
    val seedWords = remember { androidx.compose.runtime.mutableStateOf<List<String>?>(null) }

    // v0.2.27: prove-the-backup challenge + honest wiped-seed state
    val seedWiped = remember { androidx.compose.runtime.mutableStateOf(false) }
    /* v0.2.34: seed confirmed in this app session — suppress word re-reads */
    val seedConfirmedSession = remember { androidx.compose.runtime.mutableStateOf(false) }
    val challenge = remember { androidx.compose.runtime.mutableStateOf<List<Int>?>(null) }
    var challengeStep by remember { mutableStateOf(0) }
    var challengeInput by remember { mutableStateOf("") }
    var challengeError by remember { mutableStateOf<String?>(null) }
    // v0.2.40-ux (audit F3): standalone paper-verify state removed — a wiped
    // board serves no seed, so the only meaningful comparison lives in the
    // write-down challenge where the board actually serves words.

    // v0.2.26: on-chain stats (API-first — the main Miner view)
    val chainStats = remember { androidx.compose.runtime.mutableStateOf<SoftwareWallet.MinerStats?>(null) }
    val chainErr = remember { androidx.compose.runtime.mutableStateOf<String?>(null) }
    val walletAddr = remember { androidx.compose.runtime.mutableStateOf<String?>(null) }

    // v0.2.40-ux (audit F4): phone-side wallet mode, refreshed each poll —
    // watchOnly = address stored but keys not on the phone; phoneHasKeys
    // drives the "watch-only (keys on miner)" label on the Bluetooth card
    val watchOnly = remember { androidx.compose.runtime.mutableStateOf(false) }
    val phoneHasKeys = remember { androidx.compose.runtime.mutableStateOf(false) }

    // v0.2.26: on-chain stats poller — the main Miner view, works anywhere
    val actx = androidx.compose.ui.platform.LocalContext.current

    // v0.2.40-ux (audit F3): when the backup was confirmed — persisted in
    // plain quartz_settings (NOT the wallet store) so the wiped-seed card
    // can say "confirmed on <date>" instead of offering a dead-end verify
    val seedConfirmedAt = remember {
        androidx.compose.runtime.mutableStateOf(
            actx.getSharedPreferences("quartz_settings", Context.MODE_PRIVATE)
                .getLong("seed_confirmed_at", 0L)
        )
    }

    LaunchedEffect(Unit) {
        while (true) {
            val loaded = SoftwareWallet.load(actx)
            val store = WalletStore(actx)
            var storeAddr = store.getAddress()
            /* UX audit F4: remember a connected miner's address — and nothing
             * else — when this phone holds no keys, so the Wallet tab can show it
             * watch-only. Replaces only a previous watch-only address, never a
             * wallet with keys. */
            if (loaded == null && walletAddress.isNotBlank() &&
                (storeAddr == null || store.isWatchOnly())) {
                runCatching { store.saveWatchOnlyAddress(walletAddress.trim()) }
                    .onSuccess { storeAddr = walletAddress.trim() }
            }
            // v0.2.40-ux (audit F4): watch-only stores the address without
            // keys — fall back to it so the card still polls and labels
            val addr = loaded?.third ?: storeAddr
            watchOnly.value = loaded == null && storeAddr != null
            phoneHasKeys.value = loaded != null
            if (addr != null) {
                walletAddr.value = addr
                SoftwareWallet.fetchMinerStats(addr)
                    .onSuccess { chainStats.value = it; chainErr.value = null }
                    .onFailure { chainErr.value = it.message }
            } else {
                walletAddr.value = null
                chainStats.value = null
                chainErr.value = null
            }
            kotlinx.coroutines.delay(15000)
        }
    }

    // Set up BLE callbacks
    LaunchedEffect(Unit) {
        bleManager.onSeedRead = { words ->
            if (words.isEmpty()) {
                // v0.2.27: empty read = seed confirmed+wiped earlier — say so,
                // don't go silent ("no way to confirm" was this invisibility)
                seedWiped.value = true
            } else if (!seedConfirmedSession.value && seedWords.value == null) {
                /* v0.2.40: the old local-address heuristic (phone wallet
                 * controls this miner → swallow the words) is GONE. v089.24
                 * firmware zeroes the GATT seed on confirm, so a non-empty
                 * read can only come from an UNCONFIRMED board — always run
                 * the backup flow when words arrive. The heuristic misfired
                 * on re-paired+reflashed boards: fresh seed swallowed,
                 * "Seed already backed up" shown, words never displayed
                 * (2026-12-19). */
                seedWords.value = words
            }
        }
        bleManager.onSeedConfirmed = {
            seedWords.value = null
            statusMsg = "✅ Seed confirmed — mining starts"
        }
        bleManager.onScanEnded = { found ->
            isScanning = false
            statusMsg = when {
                found > 0 -> "Scan ended — tap a device to connect"
                /* v0.2.40-ux (audit F2): miners only advertise during the
                 * firmware's 5-minute `ble on` pairing window. An empty scan
                 * on a previously-set-up miner is almost always a closed
                 * window — surface the actual remedy, not a Location nag. */
                seedWiped.value || seedConfirmedSession.value ||
                    WalletStore(actx).hasWallet() ->
                    "No Quartz device advertising. If this miner was set up before, " +
                    "open its serial console and run: ble on (5-minute pairing window)"
                else -> "No BLE devices found — check Location is ON and retry"
            }
        }
        bleManager.onStatsUpdate = { newStats -> stats = newStats }
        bleManager.onAddressRead = { addr -> walletAddress = addr }
        bleManager.onConnectionChange = { connected ->
            isConnected = connected
            isScanning = false
            statusMsg = if (connected) "Connected to Quartz-Miner" else "Disconnected"
            if (connected) bleManager.startSeedOnboardingRead()
        }
        bleManager.onScanResult = { name ->
            statusMsg = "Found $name, connecting..."
        }
        bleManager.onError = { err ->
            statusMsg = "Error: $err"
            isScanning = false
        }
        /* v0.2.38: the forget must also clear the session remnants — a stale
         * stats object kept the Miner tab rendering the connected view with
         * NO scan button after a forget (2026-12-13). Reset + auto-rescan
         * so pairing resumes without hunting for a button. */
        bleManager.onForgetComplete = {
            stats = null
            isConnected = false
            /* v0.2.40-ux: after a forget, tell software-wallet users how to
             * get back to watch-only on a miner (audit follow-up) */
            statusMsg = if (WalletStore(actx).hasWallet())
                "Bond forgotten — scanning…\n" +
                "Software wallet active — to switch to watch-only on a miner: " +
                "pair the miner, then Settings → Delete Wallet."
            else "Bond forgotten — scanning…"
            isScanning = true
            /* v0.2.40: forget must also reset the seed-backup flow — the old
             * block left seedWiped/seedWords set, so re-pairing showed "Seed
             * already backed up" and skipped the backup on a board that
             * needed it (2026-12-19). */
            seedWiped.value = false
            seedWords.value = null
            seedConfirmedSession.value = false
            bleManager.startScan()
        }
        /* v0.2.33: re-entering the Miner tab while still connected — the
         * remembered states were disposed with the old composition; read
         * the seed again so the card renders.
         * v0.2.34: skip once this session confirmed — stale copies must
         * not resurrect the confirmation card. */
        if (bleManager.isConnected() && !seedConfirmedSession.value) bleManager.startSeedOnboardingRead()
    }

    // v0.2.14: no auto-disconnect when leaving the Miner screen — the BLE
    // connection now survives tab switches (disconnect via the button).

    Column(
        modifier = Modifier.fillMaxSize().padding(24.dp).verticalScroll(rememberScrollState()),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        Text("⛏️", fontSize = 48.sp)
        Spacer(Modifier.height(8.dp))
        Text("Quartz Miner", fontSize = 22.sp, fontWeight = FontWeight.Bold)
        Spacer(Modifier.height(16.dp))

        // v0.2.26: ON-CHAIN — the main Miner view (API, works anywhere)
        // v0.2.40-ux (audit F1/F6): the card is explicitly labelled as the
        // SOFTWARE WALLET address (or watch-only) so it can't be confused
        // with the Bluetooth miner card below. The node answers an unknown
        // address with an all-zero stats payload — say "no miner yet"
        // instead of "offline" over rows of zeros / a forever "loading…".
        Card(
            modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
            colors = CardDefaults.cardColors(containerColor = QuartzCard),
            shape = MaterialTheme.shapes.large
        ) {
            Column(modifier = Modifier.padding(16.dp)) {
                val st = chainStats.value
                val noMinerYet = st != null && st.blocksMined == 0 &&
                    st.lastBlockHeight == null && st.rewardsQz == 0.0 &&
                    st.liveHashrate == 0 && !st.online
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        when {
                            watchOnly.value -> "🌐 On-chain — watch-only"
                            walletAddr.value != null -> "🌐 On-chain — software wallet"
                            else -> "🌐 On-chain"
                        },
                        color = QuartzAccent, fontSize = 14.sp, fontWeight = FontWeight.SemiBold
                    )
                    Spacer(Modifier.width(6.dp))
                    Text(
                        when {
                            st?.online == true -> "● online"
                            noMinerYet -> "○ no miner yet"
                            else -> "○ offline"
                        },
                        color = if (st?.online == true) QuartzAccent else QuartzMuted,
                        fontSize = 11.sp
                    )
                }
                walletAddr.value?.let {
                    Text(
                        if (watchOnly.value) "watch-only: $it" else it,
                        fontSize = 10.sp, color = QuartzMuted,
                        fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace
                    )
                }
                if (st != null && !noMinerYet) {
                    StatRow("Blocks Mined", "${st.blocksMined}")
                    StatRow("Rewards", "%,.1f QZ".format(st.rewardsQz))
                    StatRow("Last Block", st.lastBlockHeight?.let { "#$it" } ?: "—")
                    StatRow("Live Hashrate", "${st.liveHashrate} H/s")
                    StatRow("Chain Height", "${st.chainHeight}")
                } else {
                    Text(
                        when {
                            st != null -> "this address has no miner yet"
                            walletAddr.value == null ->
                                "No wallet on this phone yet — create or restore one on the Wallet tab"
                            chainErr.value != null -> "node: ${chainErr.value}"
                            else -> "loading…"
                        },
                        color = QuartzMuted, fontSize = 13.sp
                    )
                }
            }
        }

        // v0.2.23: BT onboarding — new miner: read + confirm the seed here
        seedWords.value?.let { words ->
            Card(
                modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text("🔐 New miner detected", color = QuartzAccent, fontWeight = FontWeight.Bold)
                    Text("Write these 12 words on paper:", fontSize = 13.sp, color = QuartzMuted)
                    Spacer(Modifier.height(8.dp))
                    words.forEachIndexed { i, w ->
                        Text(
                            "${i + 1}.  $w",
                            fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                            color = QuartzText, fontSize = 14.sp
                        )
                    }
                    Spacer(Modifier.height(12.dp))
                    Text(
                        "⚠️ Anyone with these words controls the wallet. Paper only — no screenshots.",
                        fontSize = 11.sp, color = QuartzMuted, textAlign = TextAlign.Center
                    )
                    Spacer(Modifier.height(8.dp))
                    Text(
                        "📱 These words also become this phone's wallet",
                        fontSize = 11.sp, color = QuartzMuted
                    )
                    Spacer(Modifier.height(8.dp))
                    val wctx = androidx.compose.ui.platform.LocalContext.current
                    val ch = challenge.value
                    when {
                        ch == null -> Button(
                            onClick = {
                                /* v0.2.36: challenge three DIFFERENT words — a seed
                                 * can legitimately repeat a word (valid BIP-39),
                                 * but asking the same word three times looks
                                 * broken and proves nothing */
                                challenge.value = (0..11).shuffled()
                                    .distinctBy { seedWords.value?.get(it) ?: it }.take(3)
                                challengeStep = 0; challengeInput = ""; challengeError = null
                            },
                            modifier = Modifier.fillMaxWidth(),
                            colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                        ) {
                            Text("✍️ I wrote them down", color = QuartzBg, fontWeight = FontWeight.Bold)
                        }
                        challengeStep < 3 -> {
                            val idx = ch[challengeStep]
                            Text(
                                "Prove it — type word #${idx + 1}  (${challengeStep + 1}/3)",
                                color = QuartzText, fontSize = 14.sp, fontWeight = FontWeight.SemiBold
                            )
                            Spacer(Modifier.height(6.dp))
                            androidx.compose.material3.OutlinedTextField(
                                value = challengeInput,
                                onValueChange = { challengeInput = it },
                                modifier = Modifier.fillMaxWidth(),
                                singleLine = true,
                                // 2026-12-27 audit (MEDIUM-5): typed seed word — see restore fields
                                keyboardOptions = androidx.compose.foundation.text.KeyboardOptions(
                                    autoCorrect = false
                                )
                            )
                            Spacer(Modifier.height(6.dp))
                            Button(
                                onClick = {
                                    val expected = seedWords.value?.getOrNull(idx)
                                    if (expected != null && challengeInput.trim().equals(expected, ignoreCase = true)) {
                                        challengeInput = ""; challengeError = null; challengeStep++
                                        if (challengeStep >= 3) {
                                            bleManager.confirmSeedPhrase()
                                            /* v0.2.40-ux: stamp WHEN the backup was
                                             * confirmed (plain prefs, not the wallet
                                             * store) — the wiped-seed card shows it */
                                            seedConfirmedAt.value = System.currentTimeMillis()
                                            actx.getSharedPreferences("quartz_settings", Context.MODE_PRIVATE)
                                                .edit()
                                                .putLong("seed_confirmed_at", seedConfirmedAt.value)
                                                .apply()
                                            /* v0.2.34: the 3-word proof happened here — kill the
                                             * card immediately; the BLE ack races post-confirm
                                             * stack changes and stale table copies can
                                             * re-deliver the words otherwise */
                                            seedConfirmedSession.value = true
                                            seedWiped.value = true
                                            seedWords.value?.let { words ->
                                                try {
                                                    val w = SoftwareWallet.restore(words)
                                                    val store = WalletStore(wctx)
                                                    if (store.hasWallet() && store.getAddress() != w.address) {
                                                        conflictWallet = w
                                                    } else {
                                                        SoftwareWallet.save(wctx, w)
                                                        onWalletImported()
                                                    }
                                                } catch (e: Exception) {
                                                    statusMsg = "Wallet import failed: ${e.message}"
                                                }
                                            }
                                            seedWords.value = null
                                            challenge.value = null; challengeStep = 0
                                        }
                                    } else {
                                        challengeError = "Wrong word — check your paper and try again."
                                    }
                                },
                                modifier = Modifier.fillMaxWidth(),
                                colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                            ) { Text("Check", color = QuartzBg, fontWeight = FontWeight.Bold) }
                            challengeError?.let {
                                Spacer(Modifier.height(4.dp))
                                Text(it, color = androidx.compose.ui.graphics.Color(0xFFFF6B35), fontSize = 13.sp)
                            }
                        }
                    }
                }
            }
            Spacer(Modifier.height(8.dp))
        }

        // v0.2.27: honest state for already-confirmed miners
        // v0.2.40-ux (audit F3): the old "Verify my paper backup" input was a
        // dead-end here — a wiped board serves no seed words, so the only
        // comparison reference was a session-only BLE address read (empty
        // whenever it hadn't been read, and a MATCH silently overwrote the
        // phone wallet). Verification now happens ONLY where the board
        // actually serves words — the write-down challenge card above. A
        // confirmed board gets facts, not an input it can never satisfy.
        if (seedWiped.value && seedWords.value == null) {
            Card(
                modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text("🔐 Backup confirmed", color = QuartzAccent, fontWeight = FontWeight.Bold)
                    Spacer(Modifier.height(4.dp))
                    val confirmedWhen = seedConfirmedAt.value.takeIf { it > 0 }
                        ?.let {
                            java.text.SimpleDateFormat("yyyy-MM-dd", java.util.Locale.US)
                                .format(java.util.Date(it))
                        }
                        ?: "first setup"
                    Text(
                        "This miner's backup was confirmed on $confirmedWhen — " +
                        "its seed was wiped from BLE by design. " +
                        "Verify is only needed on a brand-new miner.",
                        fontSize = 12.sp, color = QuartzMuted, textAlign = TextAlign.Center
                    )
                }
            }
        }

        /* v0.2.36: close the loop — after the seed is confirmed, push WiFi
         * credentials over BLE and reboot the miner straight into mining.
         * No captive portal, no serial.
         * v0.2.37: state hoisted so typed text survives a dropped Bluetooth
         * link — the card stays visible post-confirm; Save re-enables on
         * reconnect instead of the card (and your typing) vanishing. */
        var wifiSsid by remember { mutableStateOf("") }
        var wifiPass by remember { mutableStateOf("") }
        var wifiMsg by remember { mutableStateOf<String?>(null) }
        if (seedConfirmedSession.value || seedWiped.value) {
            Card(
                modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text("📡 Miner WiFi", color = QuartzAccent, fontWeight = FontWeight.Bold)
                    Text(
                        "Send your WiFi to the miner over Bluetooth — it saves, reboots and starts mining.",
                        fontSize = 12.sp, color = QuartzMuted, textAlign = TextAlign.Center
                    )
                    Spacer(Modifier.height(8.dp))
                    androidx.compose.material3.OutlinedTextField(
                        value = wifiSsid,
                        onValueChange = { wifiSsid = it },
                        label = { Text("WiFi name (SSID)") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true
                    )
                    Spacer(Modifier.height(4.dp))
                    androidx.compose.material3.OutlinedTextField(
                        value = wifiPass,
                        onValueChange = { wifiPass = it },
                        label = { Text("WiFi password") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true,
                        // 2026-12-27 audit (MEDIUM-5): the keyboard must not learn or "fix" this
                        keyboardOptions = androidx.compose.foundation.text.KeyboardOptions(
                            autoCorrect = false
                        )
                    )
                    Spacer(Modifier.height(8.dp))
                    Button(
                        enabled = isConnected,
                        onClick = {
                            if (wifiSsid.isBlank() || wifiPass.isBlank()) {
                                wifiMsg = "Both fields are needed."
                                return@Button
                            }
                            wifiMsg = "Sending…"
                            bleManager.setWifiSsid(wifiSsid.trim()) { okS ->
                                if (!okS) { wifiMsg = "SSID write failed — tap Save again."; return@setWifiSsid }
                                bleManager.setWifiPass(wifiPass) { okP ->
                                    if (!okP) { wifiMsg = "Password write failed — tap Save again."; return@setWifiPass }
                                    wifiMsg = "Credentials saved — rebooting miner…"
                                    bleManager.rebootMiner { queued ->
                                        if (!queued) wifiMsg = "Reboot write failed — power-cycle the miner."
                                    }
                                }
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                        colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                    ) { Text("💾 Save & Reboot Miner", color = QuartzBg, fontWeight = FontWeight.Bold) }
                    if (!isConnected) {
                        Spacer(Modifier.height(6.dp))
                        Text(
                            "Bluetooth link lost — your text is kept. Reconnect to the miner to send.",
                            fontSize = 12.sp, color = QuartzMuted, textAlign = TextAlign.Center
                        )
                    }
                    wifiMsg?.let {
                        Spacer(Modifier.height(6.dp))
                        Text(it, fontSize = 12.sp, color = QuartzMuted, textAlign = TextAlign.Center)
                    }
                }
            }
        }

        /* v0.2.35: manual seed re-read — a fresh board spends its first
         * ~80s generating the wallet; pairing in that window reads zeros
         * and the card never retries on its own. */
        if (isConnected && seedWords.value == null) {
            OutlinedButton(
                onClick = { bleManager.startSeedOnboardingRead() },
                modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                colors = ButtonDefaults.outlinedButtonColors(contentColor = QuartzAccent)
            ) { Text("🔄 Re-read seed") }
        }

        /* v0.2.38: relay over BLE (firmware v089.12+ — chars 0A0C/0A0D).
         * The card only renders when the board advertises the relay status
         * characteristic; older firmware never sees it. Commands use the
         * exact serial-CLI syntax — one parser on the board serves both. */
        if (bleManager.relaySupported.value) {
            var relayPrice by remember { mutableStateOf("") }
            var relayPulse by remember { mutableStateOf("") }
            var relayMsg by remember { mutableStateOf<String?>(null) }
            val rs = bleManager.relayStatus.value
            val armed = rs?.state == "armed"
            val uri = rs?.uri
            fun relayCmd(cmd: String, label: String) {
                relayMsg = "Sending…"
                bleManager.sendRelayCommand(cmd) { ok ->
                    relayMsg = if (ok) label else "Write failed — check the link and retry"
                    if (ok) bleManager.readRelayStatus()
                }
            }
            LaunchedEffect(Unit) { bleManager.readRelayStatus() }
            Card(
                modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text("⚡ Relay", color = QuartzAccent, fontWeight = FontWeight.Bold)
                    Text(
                        "Pay-to-trigger GPIO relay — arm, test and configure over Bluetooth.",
                        fontSize = 12.sp, color = QuartzMuted, textAlign = TextAlign.Center
                    )
                    Spacer(Modifier.height(6.dp))
                    Text(
                        rs?.let {
                            when (it.state) {
                                "armed" -> "🟢 ARMED — %.2f QZ · pulse %ds · %s".format(
                                    it.priceQz, it.pulseS, if (it.fast) "fast (0-conf)" else "safe (1 conf)")
                                "receiving" -> "💰 payment seen — confirming…"
                                "fired" -> "✅ fired"
                                "expired" -> "⌛ watch expired"
                                "error" -> "⚠ error"
                                else -> "idle — not armed"
                            }
                        } ?: "reading…",
                        fontSize = 13.sp, color = QuartzAccent
                    )
                    if (armed && uri != null) {
                        Spacer(Modifier.height(2.dp))
                        Text(
                            uri, fontSize = 11.sp, color = QuartzMuted,
                            textAlign = TextAlign.Center, maxLines = 2
                        )
                    }
                    Spacer(Modifier.height(8.dp))
                    androidx.compose.material3.OutlinedTextField(
                        value = relayPrice,
                        onValueChange = { relayPrice = it },
                        label = { Text("Price (QZ), e.g. 1.5") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true
                    )
                    Spacer(Modifier.height(4.dp))
                    androidx.compose.material3.OutlinedTextField(
                        value = relayPulse,
                        onValueChange = { relayPulse = it },
                        label = { Text("Pulse seconds (optional)") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true
                    )
                    Spacer(Modifier.height(8.dp))
                    Button(
                        enabled = isConnected,
                        onClick = {
                            if (armed) {
                                relayCmd("cancel", "Watch cancelled")
                            } else {
                                val price = relayPrice.trim().toDoubleOrNull()
                                if (price == null || price <= 0.0) {
                                    relayMsg = "Enter a price first (e.g. 1.5)"
                                    return@Button
                                }
                                val pulse = relayPulse.trim().toIntOrNull()
                                val cmd = if (pulse != null && pulse > 0) "arm $price $pulse" else "arm $price"
                                relayCmd(cmd, "Armed $price QZ — relay fires on payment")
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                        colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
                    ) { Text(if (armed) "✖ Cancel watch" else "🤝 Arm relay", color = QuartzBg, fontWeight = FontWeight.Bold) }
                    Spacer(Modifier.height(6.dp))
                    androidx.compose.foundation.layout.Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(6.dp)
                    ) {
                        OutlinedButton(
                            onClick = { relayCmd("fast ${if (rs?.fast == true) 0 else 1}", "Mode set") },
                            modifier = Modifier.weight(1f),
                            contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 6.dp, vertical = 4.dp)
                        ) { Text(if (rs?.fast == true) "⚡ fast" else "🐢 safe", fontSize = 11.sp, maxLines = 1) }
                        OutlinedButton(
                            onClick = { relayCmd("invert ${if (rs?.invert == true) 0 else 1}", "Polarity set") },
                            modifier = Modifier.weight(1f),
                            contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 6.dp, vertical = 4.dp)
                        ) { Text("↕︎ invert " + (if (rs?.invert == true) "on" else "off"), fontSize = 11.sp, maxLines = 1) }
                        OutlinedButton(
                            onClick = { relayCmd("auto ${if (rs?.auto == true) 0 else 1}", "Auto re-arm set") },
                            modifier = Modifier.weight(1f),
                            contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 6.dp, vertical = 4.dp)
                        ) { Text("🔁 auto " + (if (rs?.auto == true) "on" else "off"), fontSize = 11.sp, maxLines = 1) }
                        OutlinedButton(
                            onClick = { relayCmd("test", "⚡ Test fired — pulse running") },
                            modifier = Modifier.weight(1f),
                            contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 6.dp, vertical = 4.dp)
                        ) { Text("⚡ test", fontSize = 11.sp, maxLines = 1) }
                    }
                    relayMsg?.let {
                        Spacer(Modifier.height(6.dp))
                        Text(it, fontSize = 12.sp, color = QuartzMuted, textAlign = TextAlign.Center)
                    }
                }
            }
        }

        if (!isConnected && stats == null) {
            // Not connected — show pair button
            Text(
                "📡 Local — connect your ESP32 miner via Bluetooth",
                color = QuartzMuted, fontSize = 15.sp, textAlign = TextAlign.Center,
                modifier = Modifier.padding(bottom = 24.dp)
            )

            /* v0.2.22: CONN state + Scan button ALWAYS visible above the
             * list — the old layout buried Rescan under a full list on a
             * screen that couldn't scroll */
            Text(
                bleManager.connectionState.value,
                color = QuartzAccent, fontSize = 13.sp,
                modifier = Modifier.padding(bottom = 8.dp)
            )
            Button(
                onClick = {
                    isScanning = true
                    statusMsg = "Scanning…"
                    bleManager.startScan()
                },
                modifier = Modifier.fillMaxWidth().height(48.dp),
                colors = ButtonDefaults.buttonColors(containerColor = QuartzAccent)
            ) {
                Text(if (isScanning) "🔄 Scanning…" else "🔄 Scan / Rescan", color = QuartzBg, fontWeight = FontWeight.Bold)
            }

            if (isScanning) {
                Spacer(Modifier.height(8.dp))
                CircularProgressIndicator(color = QuartzAccent, modifier = Modifier.size(32.dp))
                Spacer(Modifier.height(4.dp))
                Text("Scanning — tap your miner when it appears", color = QuartzMuted, fontSize = 14.sp)
            }
            Spacer(Modifier.height(8.dp))
            bleManager.discovered.forEach { d ->
                Button(
                    onClick = {
                        statusMsg = "Connecting to ${d.name ?: d.address}…"
                        bleManager.connectByAddress(d.address)
                    },
                    modifier = Modifier.fillMaxWidth().padding(vertical = 2.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = QuartzCard)
                ) {
                    Column {
                        Text(if (d.isQuartz) "🔮 ${d.name ?: "Quartz"}" else (d.name ?: "(unnamed)"), color = QuartzText)
                        Text(d.address, fontSize = 11.sp, color = QuartzMuted)
                    }
                }
            }

            // v0.2.18: one-screenshot diagnostics — version, radio, location,
            // permissions, scan counters. The Miner screen tells the truth.
            val ctx = androidx.compose.ui.platform.LocalContext.current
            Spacer(Modifier.height(16.dp))
            Card(
                modifier = Modifier.fillMaxWidth(),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(modifier = Modifier.padding(12.dp)) {
                    val vname = try { ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName } catch (e: Exception) { "?" }
                    val perms = com.quartz.wallet.ble.BLEPermissions.requiredPermissions().map {
                        it.substring(it.lastIndexOf('.') + 1) to
                            (androidx.core.content.ContextCompat.checkSelfPermission(ctx, it) ==
                                android.content.pm.PackageManager.PERMISSION_GRANTED)
                    }
                    val lm = ctx.getSystemService(android.content.Context.LOCATION_SERVICE) as? android.location.LocationManager
                    val locOn = lm?.isProviderEnabled(android.location.LocationManager.GPS_PROVIDER) == true ||
                        lm?.isProviderEnabled(android.location.LocationManager.NETWORK_PROVIDER) == true
                    val pm = ctx.getSystemService(android.content.Context.POWER_SERVICE) as? android.os.PowerManager
                    Text(
                        "CONN  ${bleManager.connectionState.value}\n" +
                        "DIAG  v$vname · Android ${android.os.Build.VERSION.RELEASE} · ${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}\n" +
                        "BT: ${if (bleManager.adapterOn()) "on" else "OFF"} · Location: ${if (locOn) "on" else "OFF"} · Power saver: ${if (pm?.isPowerSaveMode == true) "ON" else "off"}\n" +
                        "Perms: " + perms.joinToString(" ") { (n, ok) -> (if (ok) "✓" else "✗") + n } + "\n" +
                        "Scans: ${bleManager.scansStarted.intValue} · results heard: ${bleManager.resultsReceived.intValue} · listed: ${bleManager.discovered.size}" +
                        (bleManager.lastScanError.value?.let { "\nLast scan error: $it" } ?: ""),
                        fontSize = 10.sp,
                        fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                        color = QuartzMuted
                    )
                }
            }
        } else {
            // Connected — show mining stats
            Card(
                modifier = Modifier.fillMaxWidth(),
                colors = CardDefaults.cardColors(containerColor = QuartzCard),
                shape = MaterialTheme.shapes.large
            ) {
                Column(modifier = Modifier.padding(20.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("● ", color = QuartzAccent, fontSize = 14.sp)
                        Text("Connected · Bluetooth", color = QuartzAccent, fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
                    }
                    Spacer(Modifier.height(16.dp))

                    stats?.let { s ->
                        StatRow("Hashrate", "${s.hashRate} H/s")
                        StatRow("Total Hashes", "${s.hashCount}")
                        StatRow("Blocks Found", "${s.blocksFound}")
                        StatRow("Uptime", formatUptime(s.uptimeSeconds))
                    } ?: Text("Waiting for stats...", color = QuartzMuted, fontSize = 14.sp)

                    if (walletAddress.isNotEmpty()) {
                        Spacer(Modifier.height(12.dp))
                        Text(
                            if (phoneHasKeys.value) "Wallet Address"
                            else "Wallet Address — watch-only (keys on miner)",
                            color = QuartzMuted, fontSize = 12.sp
                        )
                        Text(
                            walletAddress,
                            color = QuartzText, fontSize = 11.sp,
                            fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace
                        )
                    }
                }
            }

            Spacer(Modifier.height(16.dp))

            OutlinedButton(
                onClick = { bleManager.disconnect() },
                modifier = Modifier.fillMaxWidth().height(48.dp)
            ) {
                Text("Disconnect", color = QuartzOrange)
            }
        }

        if (statusMsg.isNotEmpty()) {
            Spacer(Modifier.height(16.dp))
            Text(statusMsg, color = QuartzMuted, fontSize = 13.sp, textAlign = TextAlign.Center)
        }
    }
}

@Composable
fun StatRow(label: String, value: String) {
    Row(
        modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Text(label, color = QuartzMuted, fontSize = 14.sp)
        Text(value, color = QuartzText, fontSize = 14.sp, fontWeight = FontWeight.Medium)
    }
}

fun formatUptime(seconds: Long): String {
    val h = seconds / 3600
    val m = (seconds % 3600) / 60
    val s = seconds % 60
    return if (h > 0) "${h}h ${m}m ${s}s"
    else if (m > 0) "${m}m ${s}s"
    else "${s}s"
}

/* v0.2.40-ux (audit F7): one shared Delete-Wallet confirm dialog — the
 * Wallet-tab entry and the Settings entry behave identically. Takes the
 * caller's WalletStore so deleteWallet() rebuilds THAT instance's prefs
 * (a stale sibling instance would keep reporting hasWallet() == true). */
@Composable
private fun DeleteWalletDialog(
    store: WalletStore,
    onDismiss: () -> Unit,
    onDeleted: () -> Unit
) {
    val context = androidx.compose.ui.platform.LocalContext.current
    var confirmText by remember { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Delete wallet?") },
        text = {
            Column {
                Text("This permanently removes your seed phrase and keys from this phone.", fontSize = 14.sp)
                Spacer(Modifier.height(8.dp))
                Text(
                    "Your QZ is ONLY recoverable with your 12-word backup phrase. " +
                    "If you don't have it written down, it will be gone forever.",
                    color = QuartzOrange, fontSize = 14.sp
                )
                Spacer(Modifier.height(12.dp))
                OutlinedTextField(
                    value = confirmText,
                    onValueChange = { confirmText = it },
                    label = { Text("Type DELETE to confirm") },
                    modifier = Modifier.fillMaxWidth(),
                    singleLine = true
                )
            }
        },
        confirmButton = {
            TextButton(
                onClick = {
                    try {
                        store.deleteWallet()
                        onDeleted()
                    } catch (e: Exception) {
                        android.widget.Toast.makeText(
                            context,
                            "Delete failed: ${e.message ?: e.javaClass.simpleName}",
                            android.widget.Toast.LENGTH_LONG
                        ).show()
                    } finally {
                        onDismiss()
                    }
                },
                enabled = confirmText.trim() == "DELETE"
            ) { Text("Delete", color = QuartzOrange, fontWeight = FontWeight.Bold) }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("Cancel") }
        }
    )
}

@Composable
fun SettingsScreen(bleManager: QuartzBLEManager, onWalletDeleted: () -> Unit = {}) {
    val context = androidx.compose.ui.platform.LocalContext.current
    val store = remember { WalletStore(context) }
    // v0.2.9: node settings in plain "quartz_settings" (NOT the encrypted wallet file)
    val prefs = remember { context.getSharedPreferences("quartz_settings", Context.MODE_PRIVATE) }
    var nodeUrl by remember {
        val legacy = context.getSharedPreferences("quartz_wallet", Context.MODE_PRIVATE)
            .getString("node_url", null)
        mutableStateOf(prefs.getString("node_url", null) ?: legacy ?: SoftwareWallet.DEFAULT_NODE_URL)
    }
    var showConfirm by remember { mutableStateOf(false) }
    var deleted by remember { mutableStateOf(false) }
    var showForgetMiner by remember { mutableStateOf(false) }
    var forgetResult by remember { mutableStateOf<String?>(null) }
    var nodeSavedMsg by remember { mutableStateOf<String?>(null) }
    var nodeErr by remember { mutableStateOf<String?>(null) }
    var minerNode by remember { mutableStateOf<String?>(null) }
    var minerNodeMsg by remember { mutableStateOf<String?>(null) }

    Column(modifier = Modifier.fillMaxSize().padding(20.dp)) {
        Text("Settings", fontSize = 24.sp, fontWeight = FontWeight.Bold)
        Spacer(Modifier.height(24.dp))

        Text("🌐 Wallet node", color = QuartzAccent, fontWeight = FontWeight.Bold)
        Spacer(Modifier.height(8.dp))
        OutlinedTextField(
            value = nodeUrl,
            onValueChange = { nodeUrl = it; nodeErr = null },
            label = { Text("Wallet node URL") },
            placeholder = { Text(SoftwareWallet.DEFAULT_NODE_URL) },
            supportingText = { Text("The node this app talks to for balances and sends. " +
                "Your miner's node is separate — set it on the ⛏ Miner card below.") },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true,
            isError = nodeErr != null
        )
        nodeErr?.let {
            Spacer(Modifier.height(4.dp))
            Text(it, fontSize = 12.sp, color = QuartzOrange)
        }
        Spacer(Modifier.height(8.dp))
        Row {
            Button(
                onClick = {
                    val url = nodeUrl.trim()
                    if (!url.startsWith("http://") && !url.startsWith("https://")) {
                        nodeErr = "URL must start with http:// or https://"
                        return@Button
                    }
                    SoftwareWallet.setNodeUrl(url)
                    prefs.edit().putString("node_url", SoftwareWallet.NODE_URL).apply()
                    nodeUrl = url
                    nodeErr = null
                    nodeSavedMsg = "✓ Saved — wallet node: $url"
                    android.widget.Toast.makeText(context, "Wallet node saved",
                        android.widget.Toast.LENGTH_SHORT).show()
                },
                modifier = Modifier.height(44.dp)
            ) { Text("Save Node") }
            Spacer(Modifier.width(12.dp))
            OutlinedButton(
                onClick = {
                    nodeUrl = SoftwareWallet.DEFAULT_NODE_URL
                    SoftwareWallet.setNodeUrl(SoftwareWallet.DEFAULT_NODE_URL)
                    prefs.edit().remove("node_url").apply()
                    nodeErr = null
                    nodeSavedMsg = "↺ Reset to default (${SoftwareWallet.DEFAULT_NODE_URL})"
                },
                modifier = Modifier.height(44.dp)
            ) { Text("Reset") }
        }
        nodeSavedMsg?.let {
            Spacer(Modifier.height(6.dp))
            Text(it, fontSize = 12.sp, color = QuartzMuted)
        }
        Spacer(Modifier.height(24.dp))

        /* v0.2.35: miner reset — stale bonds after a board erase/reflash
         * silently kill the encrypted seed read; this is the in-app
         * equivalent of Android Bluetooth settings → Forget */
        Card(
            modifier = Modifier.fillMaxWidth(),
            colors = CardDefaults.cardColors(containerColor = QuartzCard),
            shape = MaterialTheme.shapes.large
        ) {
            Column(modifier = Modifier.padding(16.dp)) {
                Text("📡 Miner", color = QuartzAccent, fontWeight = FontWeight.Bold)
                Spacer(Modifier.height(4.dp))
                Text(
                    "Reflashed or erased your board? Drop the old Bluetooth pairing here — stale bonds silently block the seed read.",
                    fontSize = 12.sp, color = QuartzMuted
                )
                Spacer(Modifier.height(8.dp))
                OutlinedButton(
                    onClick = { showForgetMiner = true },
                    modifier = Modifier.fillMaxWidth().height(44.dp)
                ) { Text("🔗 Forget Quartz Miner") }
                forgetResult?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, fontSize = 12.sp, color = QuartzMuted)
                }
                Spacer(Modifier.height(12.dp))
                Text("⛏ Miner node", color = QuartzAccent, fontWeight = FontWeight.Bold)
                Spacer(Modifier.height(4.dp))
                Text(
                    "Where this board submits blocks. Read it over BLE, edit, send back — " +
                    "the board reboots and mines to the new endpoint.",
                    fontSize = 12.sp, color = QuartzMuted
                )
                Spacer(Modifier.height(8.dp))
                OutlinedButton(
                    onClick = {
                        bleManager.readNodeEndpoint { spec ->
                            minerNode = spec
                            minerNodeMsg = if (spec != null) "Current: $spec"
                                           else "Could not read — pair a miner on the Miner tab first."
                        }
                    },
                    modifier = Modifier.fillMaxWidth().height(44.dp)
                ) { Text("📖 Read node from miner") }
                minerNode?.let {
                    Spacer(Modifier.height(8.dp))
                    OutlinedTextField(
                        value = minerNode ?: "",
                        onValueChange = { minerNode = it },
                        label = { Text("Miner node (host[:port] — no scheme)") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true
                    )
                    Spacer(Modifier.height(8.dp))
                    Button(
                        onClick = {
                            val spec2 = (minerNode ?: "").trim()
                                .removePrefix("https://").removePrefix("http://")
                            if (spec2.length < 7) {
                                minerNodeMsg = "Endpoint too short — host[:port] only"
                                return@Button
                            }
                            bleManager.writeNodeEndpoint(spec2) { ok ->
                                if (ok) {
                                    bleManager.rebootMiner { }
                                    minerNodeMsg = "✓ Sent — board reboots and mines to $spec2"
                                } else minerNodeMsg = "Send failed — is a miner connected?"
                            }
                        },
                        modifier = Modifier.fillMaxWidth().height(44.dp)
                    ) { Text("📤 Send to miner") }
                }
                minerNodeMsg?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, fontSize = 12.sp, color = QuartzMuted)
                }
            }
        }
        Spacer(Modifier.height(12.dp))

        OutlinedButton(onClick = {}, modifier = Modifier.fillMaxWidth().height(52.dp)) {
            Text("📤 Export Wallet")
        }
        Spacer(Modifier.height(12.dp))
        Button(
            onClick = { deleted = false; showConfirm = true },
            enabled = store.hasWallet(),
            modifier = Modifier.fillMaxWidth().height(52.dp),
            colors = ButtonDefaults.buttonColors(containerColor = QuartzOrange)
        ) { Text(if (store.hasWallet()) "🗑 Delete Wallet" else "🗑 No Wallet on This Phone") }

        if (!store.hasWallet()) {
            Spacer(Modifier.height(8.dp))
            Text(
                if (deleted) "✓ Wallet deleted. Go to the Wallet tab to create or restore one."
                else "No wallet found on this phone.",
                color = QuartzMuted, fontSize = 13.sp
            )
        }
    }

    if (showForgetMiner) {
        AlertDialog(
            onDismissRequest = { showForgetMiner = false },
            title = { Text("Forget Quartz Miner?") },
            text = {
                Text(
                    "Removes the Bluetooth pairing and disconnects. Your wallet, keys and settings are untouched. " +
                    "Use this after erasing or reflashing a board, or when pairing acts up.",
                    fontSize = 14.sp
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    showForgetMiner = false
                    bleManager.forgetMiner { removed ->
                        forgetResult = if (removed > 0) "✓ Bond removed. Scan on the Miner tab to pair fresh."
                                       else "No bond was found — nothing to remove."
                    }
                }) { Text("Forget") }
            },
            dismissButton = {
                TextButton(onClick = { showForgetMiner = false }) { Text("Cancel") }
            }
        )
    }

    if (showConfirm) {
        DeleteWalletDialog(
            store = store,
            onDismiss = { showConfirm = false },
            onDeleted = {
                deleted = true
                onWalletDeleted()
            }
        )
    }
}
