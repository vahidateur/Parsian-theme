<?php
/**
 * Durability + privacy acceptance tests.
 * Run: wp eval-file tests/pa-durability-test.php
 */
if ( ! defined( 'WP_CLI' ) || ! WP_CLI ) {
	exit( 1 );
}
$GLOBALS['pa_dur_pass'] = 0;
$GLOBALS['pa_dur_fail'] = 0;
function pa_dur_assert( $condition, $label ) {
	if ( $condition ) {
		$GLOBALS['pa_dur_pass']++;
		WP_CLI::log( 'PASS: ' . $label );
	} else {
		$GLOBALS['pa_dur_fail']++;
		WP_CLI::warning( 'FAIL: ' . $label );
	}
}

global $wpdb;
$GLOBALS['pa_dur_bale_calls'] = 0;
add_filter(
	'pre_http_request',
	function ( $pre, $args, $url ) {
		if ( false === strpos( (string) $url, 'tapi.bale.ai' ) ) {
			return $pre;
		}
		$GLOBALS['pa_dur_bale_calls']++;
		return array(
			'response' => array( 'code' => 200, 'message' => 'OK' ),
			'body'     => wp_json_encode( array( 'ok' => true, 'result' => array( 'message_id' => 1 ) ) ),
			'headers'  => array(),
			'cookies'  => array(),
		);
	},
	10,
	3
);
set_theme_mod( 'pm_bale_token', 'dur-test-token' );

function pa_dur_cleanup_chat( $chat_key ) {
	global $wpdb;
	$cid = (int) $wpdb->get_var( $wpdb->prepare( "SELECT id FROM " . pa_table( 'conversations' ) . " WHERE channel = %s AND external_key = %s", 'bale', $chat_key ) );
	if ( $cid ) {
		$wpdb->delete( pa_table( 'messages' ), array( 'conversation_id' => $cid ) );
		$wpdb->delete( pa_table( 'events' ), array( 'conversation_id' => $cid ) );
		$wpdb->delete( pa_table( 'conversations' ), array( 'id' => $cid ) );
	}
	return $cid;
}

/**
 * Make a fixture genuinely stale for retention.
 *
 * The conversation timestamp alone is not enough: a recent message protects
 * the conversation through the prune's recent-message guard. Backdate the
 * conversation, its messages, and its events together.
 *
 * @param int $cid Conversation id.
 * @return void
 */
function pa_dur_make_stale( $cid ) {
	global $wpdb;
	$cid = absint( $cid );
	if ( ! $cid ) {
		return;
	}
	$when = '2000-01-01 00:00:00';
	$wpdb->query( $wpdb->prepare( "UPDATE " . pa_table( 'conversations' ) . " SET updated_at = %s WHERE id = %d", $when, $cid ) );
	$wpdb->query( $wpdb->prepare( "UPDATE " . pa_table( 'messages' ) . " SET created_at = %s WHERE conversation_id = %d", $when, $cid ) );
	$wpdb->query( $wpdb->prepare( "UPDATE " . pa_table( 'events' ) . " SET created_at = %s WHERE conversation_id = %d", $when, $cid ) );
}

// 1. Concurrent duplicate claim: loser is rejected even on race.
$wpdb->query( "DELETE FROM " . pa_table( 'processed_updates' ) . " WHERE provider = 'bale' AND update_id IN ('dur-race')" );
pa_dur_assert( true === pa_claim_update( 'dur-race' ), 'first claim wins' );
pa_dur_assert( false === pa_claim_update( 'dur-race' ), 'concurrent duplicate rejected' );
$wpdb->query( "DELETE FROM " . pa_table( 'processed_updates' ) . " WHERE provider = 'bale' AND update_id IN ('dur-race')" );

// 2. Duplicate worker is treated as queued, never executed inline.
pa_dur_cleanup_chat( 'bale:dur-sched' );
$parsed = array( 'update_id' => 'dur-sched', 'chat_id' => 'dur-sched', 'text' => 'تست زمان‌بندی', 'from_id' => 'dur-sched' );
$repo = new PA_Conversation_Repository();
$cid = $repo->find_or_create( 'bale', 'bale:dur-sched', 0 );
wp_schedule_single_event( time(), 'pa_bale_reply', array( $cid, 'dur-sched' ) );
$bale_before = $GLOBALS['pa_dur_bale_calls'];
$queued = pa_schedule_bale_worker( 'pa_bale_reply', array( $cid, 'dur-sched' ) );
pa_dur_assert( 'queued' === $queued['status'], 'duplicate event is classified as already queued' );
pa_dur_assert( 'duplicate_event' === $queued['code'], 'duplicate classification uses WP error information' );
$assistant_before = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND role = 'assistant'", $cid ) );
pa_dur_assert( 0 === $assistant_before, 'duplicate scheduling does not execute the worker inline' );
pa_dur_assert( $bale_before === $GLOBALS['pa_dur_bale_calls'], 'duplicate scheduling performs no outbound call' );
wp_clear_scheduled_hook( 'pa_bale_reply', array( $cid, 'dur-sched' ) );
pa_dur_cleanup_chat( 'bale:dur-sched' );

// Genuine scheduling failure: persisted + audited + recoverable, no inline work.
pa_dur_cleanup_chat( 'bale:dur-fail' );
$parsed = array( 'update_id' => 'dur-fail', 'chat_id' => 'dur-fail', 'text' => 'تست شکست زمان‌بندی', 'from_id' => 'dur-fail' );
pa_claim_update( 'dur-fail' );
$GLOBALS['pa_dur_block_schedule'] = true;
add_filter(
	'pre_schedule_event',
	function ( $pre, $event, $wp_error ) {
		if ( ! empty( $GLOBALS['pa_dur_block_schedule'] ) && isset( $event->hook ) && 'pa_bale_reply' === $event->hook ) {
			return false;
		}
		return $pre;
	},
	10,
	3
);
$bale_before = $GLOBALS['pa_dur_bale_calls'];
$stored = pa_store_bale_update( $parsed );
$GLOBALS['pa_dur_block_schedule'] = false;
pa_dur_assert( is_int( $stored ) && $stored > 0, 'failed scheduling still persists the update' );
$user_rows = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND role = 'user'", $stored ) );
$assistant_rows = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND role = 'assistant'", $stored ) );
pa_dur_assert( 1 === $user_rows && 0 === $assistant_rows, 'genuine failure leaves one persisted user message and no inline answer' );
pa_dur_assert( $bale_before === $GLOBALS['pa_dur_bale_calls'], 'genuine failure performs no outbound call in the webhook path' );
$failure_payload = (string) $wpdb->get_var( $wpdb->prepare( "SELECT payload FROM " . pa_table( 'events' ) . " WHERE conversation_id = %d AND event = 'bale_schedule_failed' ORDER BY id DESC LIMIT 1", $stored ) );
pa_dur_assert( false !== strpos( $failure_payload, 'pre_schedule_event_false' ), 'genuine failure reason is audited' );
pa_dur_assert( false === wp_next_scheduled( 'pa_bale_reply', array( $stored, 'dur-fail' ) ), 'failed worker is not left half-scheduled' );

// Recovery answers the pending update exactly once.
$wpdb->query( $wpdb->prepare( "UPDATE " . pa_table( 'messages' ) . " SET created_at = %s WHERE conversation_id = %d AND role = 'user'", '2000-01-01 00:00:00', $stored ) );
$bale_before = $GLOBALS['pa_dur_bale_calls'];
pa_recover_pending( 15 );
$assistant_after = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND role = 'assistant'", $stored ) );
$bale_after = $GLOBALS['pa_dur_bale_calls'];
pa_dur_assert( 1 === $assistant_after && 1 === ( $bale_after - $bale_before ), 'recovery answers and sends once' );
pa_recover_pending( 15 );
$assistant_again = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND role = 'assistant'", $stored ) );
pa_dur_assert( 1 === $assistant_again && $bale_after === $GLOBALS['pa_dur_bale_calls'], 'second recovery run is a no-op' );
$wpdb->query( "DELETE FROM " . pa_table( 'processed_updates' ) . " WHERE provider = 'bale' AND update_id IN ('dur-fail')" );
pa_dur_cleanup_chat( 'bale:dur-fail' );

// 3. Recovery worker redrives stale unanswered updates.
pa_dur_cleanup_chat( 'bale:dur-rec' );
$rcid = $repo->find_or_create( 'bale', 'bale:dur-rec', 0 );
$repo->add_message( $rcid, 'user', 'پیام بی‌پاسخ' );
// Backdate the user message past the staleness cutoff.
$wpdb->query( $wpdb->prepare( "UPDATE " . pa_table( 'messages' ) . " SET created_at = %s WHERE conversation_id = %d AND role = 'user'", '2000-01-01 00:00:00', $rcid ) );
$pending = pa_pending_replies( 15 );
$found = false;
foreach ( $pending as $job ) {
	if ( $job['conversation_id'] === $rcid ) {
		$found = true;
		break;
	}
}
pa_dur_assert( $found, 'stale unanswered update is discoverable' );
$recovered = pa_recover_pending( 15 );
pa_dur_assert( $recovered >= 1, 'recovery worker processes pending updates' );
$assistant_rec = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND role = 'assistant'", $rcid ) );
pa_dur_assert( 1 === $assistant_rec, 'recovered update gets exactly one reply' );
pa_dur_cleanup_chat( 'bale:dur-rec' );

// 4. Rate-limited drops are excluded from recovery.
pa_dur_cleanup_chat( 'bale:dur-rl' );
$rlcid = $repo->find_or_create( 'bale', 'bale:dur-rl', 0 );
$repo->add_message( $rlcid, 'user', 'spam' );
$wpdb->query( $wpdb->prepare( "UPDATE " . pa_table( 'messages' ) . " SET created_at = %s WHERE conversation_id = %d AND role = 'user'", '2000-01-01 00:00:00', $rlcid ) );
$repo->audit( $rlcid, 'bale_rate_limited', array() );
$pending2 = pa_pending_replies( 15 );
$rl_found = false;
foreach ( $pending2 as $job ) {
	if ( $job['conversation_id'] === $rlcid ) {
		$rl_found = true;
		break;
	}
}
pa_dur_assert( ! $rl_found, 'rate-limited drops are not recovered' );
pa_dur_cleanup_chat( 'bale:dur-rl' );

// 5. Exporter + eraser.
$exp_user = wp_create_user( 'pa_durtest', wp_generate_password( 12, false ), 'pa_durtest@example.com' );
$exp_cid = $repo->find_or_create( 'bale', 'bale:dur-exp', $exp_user );
$repo->add_message( $exp_cid, 'user', 'متن شخصی' );
$repo->add_message( $exp_cid, 'assistant', 'پاسخ' );
$export = pa_data_exporter( 'pa_durtest@example.com' );
pa_dur_assert( ! empty( $export['data'] ) && false !== strpos( $export['data'][0]['data'][2]['value'], 'متن شخصی' ), 'exporter returns user transcript' );
$erased = pa_data_eraser( 'pa_durtest@example.com' );
pa_dur_assert( ! empty( $erased['items_removed'] ), 'eraser removes user data' );
$gone = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $exp_cid ) );
pa_dur_assert( 0 === $gone, 'erased conversation fully removed' );
wp_delete_user( $exp_user );

// 6. Retention policy: closed old conversations pruned, open kept.
update_option( 'pa_retention_days', 1, false );
$old_cid = $repo->find_or_create( 'bale', 'bale:dur-old', 0 );
$repo->add_message( $old_cid, 'user', 'قدیمی' );
$repo->set_status( $old_cid, 'closed' );
pa_dur_make_stale( $old_cid );
$open_cid = $repo->find_or_create( 'bale', 'bale:dur-open', 0 );
$repo->add_message( $open_cid, 'user', 'باز' );
pa_dur_make_stale( $open_cid );
pa_prune();
$old_gone = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $old_cid ) );
$open_kept = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $open_cid ) );
pa_dur_assert( 0 === $old_gone, 'closed conversation past retention is pruned' );
pa_dur_assert( 1 === $open_kept, 'open conversation is never pruned by retention' );
pa_dur_cleanup_chat( 'bale:dur-old' );
pa_dur_cleanup_chat( 'bale:dur-open' );

// 7. delete_user performs documented immediate erasure.
$du_email = 'pa_dutest_' . wp_generate_password( 6, false, false ) . '@example.com';
$du_user = wp_create_user( 'pa_dutest_' . wp_generate_password( 6, false, false ), wp_generate_password( 12, false ), $du_email );
$du_cid = $repo->find_or_create( 'bale', 'bale:dur-du', $du_user );
$repo->add_message( $du_cid, 'user', 'حساب حذف‌شونده' );
wp_delete_user( $du_user );
$du_conv = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $du_cid ) );
$du_text = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $du_cid ) );
$du_map = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'privacy_subjects' ) . " WHERE wp_user_id = %d", $du_user ) );
pa_dur_assert( 0 === $du_conv && 0 === $du_text && 0 === $du_map, 'deleted user data is erased immediately' );
pa_dur_cleanup_chat( 'bale:dur-du' );

// 8. Link -> unlink -> export/erase across multiple conversations, with
// an unrelated user whose data must survive.
$lc_email = 'pa_lifecycle_' . wp_generate_password( 6, false, false ) . '@example.com';
$lc_user = wp_create_user( 'pa_lifecycle_' . wp_generate_password( 6, false, false ), wp_generate_password( 12, false ), $lc_email );
$lc_a = $repo->find_or_create( 'bale', 'bale:dur-life-a', $lc_user );
$repo->add_message( $lc_a, 'user', 'لایف‌سایکل یک' );
$repo->add_message( $lc_a, 'assistant', 'پاسخ یک' );
$lc_b = $repo->find_or_create( 'bale', 'bale:dur-life-b', $lc_user );
$repo->add_message( $lc_b, 'user', 'لایف‌سایکل دو' );
$lc_subject = (string) $wpdb->get_var( $wpdb->prepare( "SELECT subject_hash FROM " . pa_table( 'privacy_subjects' ) . " WHERE wp_user_id = %d", $lc_user ) );
pa_dur_assert( '' !== $lc_subject, 'linked user has a pseudonymous privacy subject' );

$other_email = 'pa_other_' . wp_generate_password( 6, false, false ) . '@example.com';
$other_user = wp_create_user( 'pa_other_' . wp_generate_password( 6, false, false ), wp_generate_password( 12, false ), $other_email );
$other_cid = $repo->find_or_create( 'bale', 'bale:dur-life-other', $other_user );
$repo->add_message( $other_cid, 'user', 'دادهٔ کاربر دیگر' );

pa_link_remove( 'dur-life-a' );
pa_link_remove( 'dur-life-b' );
$lc_row = $wpdb->get_row( $wpdb->prepare( "SELECT wp_user_id, status FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $lc_a ), ARRAY_A );
pa_dur_assert( '0' === (string) $lc_row['wp_user_id'] && 'closed' === $lc_row['status'], 'unlink detaches the account and closes the conversation' );
$lc_map_after_unlink = (string) $wpdb->get_var( $wpdb->prepare( "SELECT subject_hash FROM " . pa_table( 'privacy_subjects' ) . " WHERE wp_user_id = %d", $lc_user ) );
pa_dur_assert( $lc_map_after_unlink === $lc_subject, 'unlink keeps the privacy mapping for export/erasure' );

$export_after = pa_data_exporter( $lc_email );
$export_text = '';
foreach ( (array) $export_after['data'] as $export_item ) {
	foreach ( (array) $export_item['data'] as $export_field ) {
		if ( isset( $export_field['name'] ) && 'متن گفتگو' === $export_field['name'] ) {
			$export_text .= (string) $export_field['value'];
		}
	}
}
pa_dur_assert( false !== strpos( $export_text, 'لایف‌سایکل یک' ) && false !== strpos( $export_text, 'لایف‌سایکل دو' ), 'exporter finds history after unlink' );
pa_dur_assert( false === strpos( $export_text, 'دادهٔ کاربر دیگر' ), 'exporter never includes another user data' );

$erased_lifecycle = pa_data_eraser( $lc_email );
$lc_messages_left = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE privacy_subject = %s", $lc_subject ) );
$lc_map_left = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'privacy_subjects' ) . " WHERE wp_user_id = %d", $lc_user ) );
pa_dur_assert( ! empty( $erased_lifecycle['items_removed'] ) && 0 === $lc_messages_left && 0 === $lc_map_left, 'eraser removes unlinked history and the mapping' );
$other_text = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND text = %s", $other_cid, 'دادهٔ کاربر دیگر' ) );
pa_dur_assert( 1 === $other_text, 'erasure does not affect another user conversation' );
$repeat_erase = pa_data_eraser( $lc_email );
pa_dur_assert( 0 === (int) $repeat_erase['items_removed'], 'repeated erasure is idempotent' );

// 9. Unlinked conversations remain covered by retention.
$ret_email = 'pa_ret_' . wp_generate_password( 6, false, false ) . '@example.com';
$ret_user = wp_create_user( 'pa_ret_' . wp_generate_password( 6, false, false ), wp_generate_password( 12, false ), $ret_email );
$ret_cid = $repo->find_or_create( 'bale', 'bale:dur-life-ret', $ret_user );
$repo->add_message( $ret_cid, 'user', 'گفتگوی رهاشده' );
pa_link_remove( 'dur-life-ret' );
pa_dur_make_stale( $ret_cid );
update_option( 'pa_retention_days', 1, false );
pa_prune();
$ret_gone = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $ret_cid ) );
pa_dur_assert( 0 === $ret_gone, 'retention prunes unlinked conversations' );

wp_delete_user( $lc_user );
wp_delete_user( $other_user );
wp_delete_user( $ret_user );
pa_dur_cleanup_chat( 'bale:dur-life-a' );
pa_dur_cleanup_chat( 'bale:dur-life-b' );
pa_dur_cleanup_chat( 'bale:dur-life-other' );
pa_dur_cleanup_chat( 'bale:dur-life-ret' );

remove_theme_mod( 'pm_bale_token' );

// 10. S2.1 regression: a conversation reopened after candidate selection
// must survive pruning with its new message and full history intact.
update_option( 'pa_retention_days', 1, false );
$race_cid = $repo->find_or_create( 'bale', 'bale:dur-prune-race', 0 );
$repo->add_message( $race_cid, 'user', 'پیام پیش از پاکسازی' );
$repo->set_status( $race_cid, 'closed' );
pa_dur_make_stale( $race_cid );
$GLOBALS['pa_dur_race_cid']     = (int) $race_cid;
$GLOBALS['pa_dur_race_injected'] = false;
function pa_dur_inject_reopen_during_prune( $query ) {
	if ( ! $GLOBALS['pa_dur_race_injected']
		&& false !== strpos( $query, "status != 'open'" )
		&& false !== strpos( $query, 'LIMIT 500' ) ) {
		$GLOBALS['pa_dur_race_injected'] = true;
		$repo = new PA_Conversation_Repository();
		$repo->add_message( (int) $GLOBALS['pa_dur_race_cid'], 'user', 'پیام در حین پاکسازی' );
	}
	return $query;
}
add_filter( 'query', 'pa_dur_inject_reopen_during_prune' );
pa_prune();
remove_filter( 'query', 'pa_dur_inject_reopen_during_prune' );
$race_alive = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $race_cid ) );
$race_msgs  = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $race_cid ) );
$race_text  = (string) $wpdb->get_var( $wpdb->prepare( "SELECT text FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d AND text = %s", $race_cid, 'پیام در حین پاکسازی' ) );
pa_dur_assert( $GLOBALS['pa_dur_race_injected'], 'prune injected a concurrent reopen' );
pa_dur_assert( 1 === $race_alive && 2 === $race_msgs, 'reopened conversation and both messages survive pruning' );
pa_dur_assert( '' !== $race_text, 'new message written during prune is preserved' );

// 11. S2.1 regression: a new message inserted after candidate selection
// (without a status change) also invalidates the stale prune claim.
$msg_cid = $repo->find_or_create( 'bale', 'bale:dur-prune-msg', 0 );
$repo->add_message( $msg_cid, 'user', 'پیام قدیمی' );
$repo->set_status( $msg_cid, 'closed' );
pa_dur_make_stale( $msg_cid );
$GLOBALS['pa_dur_msg_cid']     = (int) $msg_cid;
$GLOBALS['pa_dur_msg_injected'] = false;
function pa_dur_inject_message_during_prune( $query ) {
	if ( ! $GLOBALS['pa_dur_msg_injected']
		&& false !== strpos( $query, "status != 'open'" )
		&& false !== strpos( $query, 'LIMIT 500' ) ) {
		$GLOBALS['pa_dur_msg_injected'] = true;
		$wpdb = $GLOBALS['wpdb'];
		$wpdb->insert(
			pa_table( 'messages' ),
			array(
				'conversation_id' => (int) $GLOBALS['pa_dur_msg_cid'],
				'role'            => 'user',
				'text'            => 'پیام جدید',
				'privacy_subject' => '',
				'created_at'      => current_time( 'mysql' ),
			),
			array( '%d', '%s', '%s', '%s', '%s' )
		);
	}
	return $query;
}
add_filter( 'query', 'pa_dur_inject_message_during_prune' );
pa_prune();
remove_filter( 'query', 'pa_dur_inject_message_during_prune' );
$msg_alive = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $msg_cid ) );
$msg_count = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $msg_cid ) );
pa_dur_assert( 1 === $msg_alive && 2 === $msg_count, 'conversation with a new message during prune is not deleted' );

// 12. S2.1 regression: escalated conversations retain their existing
// retention behavior (eligible when stale, pruned when untouched).
$esc_cid = $repo->find_or_create( 'bale', 'bale:dur-prune-escalated', 0 );
$repo->add_message( $esc_cid, 'user', 'پیام ارجاع‌شده' );
$repo->set_status( $esc_cid, 'escalated' );
pa_dur_make_stale( $esc_cid );
pa_prune();
$esc_gone = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $esc_cid ) );
pa_dur_assert( 0 === $esc_gone, 'stale escalated conversation is still pruned (behavior preserved)' );

// 13. S2.1 regression: a failure during the prune transaction cannot leave
// a deleted conversation with orphaned message rows.
$fail_cid = $repo->find_or_create( 'bale', 'bale:dur-prune-failure', 0 );
$repo->add_message( $fail_cid, 'user', 'پیام قبل از شکست' );
$repo->set_status( $fail_cid, 'closed' );
pa_dur_make_stale( $fail_cid );
$GLOBALS['pa_dur_fail_cid'] = (int) $fail_cid;
function pa_dur_fail_messages_delete( $query ) {
	$cid = (int) $GLOBALS['pa_dur_fail_cid'];
	if ( $cid && false !== strpos( $query, 'DELETE FROM ' . pa_table( 'messages' ) ) && false !== strpos( $query, 'conversation_id = ' . $cid ) ) {
		return 'DELETE FROM ' . pa_table( 'no_such_table_s21' ) . ' WHERE conversation_id = ' . $cid;
	}
	return $query;
}
$wpdb->suppress_errors( true );
add_filter( 'query', 'pa_dur_fail_messages_delete' );
pa_prune();
remove_filter( 'query', 'pa_dur_fail_messages_delete' );
$wpdb->suppress_errors( false );
$fail_alive = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $fail_cid ) );
$fail_msgs  = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $fail_cid ) );
pa_dur_assert( 1 === $fail_alive && 1 === $fail_msgs, 'partial prune failure rolls back, leaving conversation and messages consistent' );

delete_option( 'pa_retention_days' );
pa_dur_cleanup_chat( 'bale:dur-prune-race' );
pa_dur_cleanup_chat( 'bale:dur-prune-msg' );
pa_dur_cleanup_chat( 'bale:dur-prune-escalated' );
pa_dur_cleanup_chat( 'bale:dur-prune-failure' );

// 14. S2.1 failure injection: add_message conversation UPDATE failure must
// fail closed (no message row, no misleading success).
$upd_cid = $repo->find_or_create( 'bale', 'bale:dur-msg-updfail', 0 );
$GLOBALS['pa_dur_updfail_cid'] = (int) $upd_cid;
function pa_dur_fail_conversation_update( $query ) {
	$cid = (int) $GLOBALS['pa_dur_updfail_cid'];
	if ( $cid && false !== strpos( $query, 'UPDATE ' ) && false !== strpos( $query, pa_table( 'conversations' ) ) && false !== strpos( $query, (string) $cid ) ) {
		return 'UPDATE ' . pa_table( 'no_such_table_s21' ) . " SET updated_at = '2000-01-01 00:00:00' WHERE id = " . $cid;
	}
	return $query;
}
$wpdb->suppress_errors( true );
add_filter( 'query', 'pa_dur_fail_conversation_update' );
$upd_result = $repo->add_message( $upd_cid, 'user', 'پیام با شکست بهروزرسانی' );
remove_filter( 'query', 'pa_dur_fail_conversation_update' );
$wpdb->suppress_errors( false );
$upd_msgs = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $upd_cid ) );
pa_dur_assert( 0 === (int) $upd_result && 0 === $upd_msgs, 'add_message fails closed when conversation activity UPDATE fails' );

// 15. S2.1 failure injection: message INSERT failure returns 0 and leaves
// the (already updated) conversation without a message — understood outcome.
$ins_cid = $repo->find_or_create( 'bale', 'bale:dur-msg-insfail', 0 );
$GLOBALS['pa_dur_insfail_cid'] = (int) $ins_cid;
function pa_dur_fail_message_insert( $query ) {
	$cid = (int) $GLOBALS['pa_dur_insfail_cid'];
	// $wpdb->insert() wraps identifiers in backticks, so match the statement
	// prefix and the table name independently instead of as one substring.
	$is_messages_insert = (bool) preg_match(
		'/^\s*INSERT\s+INTO\s+`?' . preg_quote( pa_table( 'messages' ), '/' ) . '`?\s/i',
		$query
	);
	if ( $cid && $is_messages_insert && false !== strpos( $query, (string) $cid ) ) {
		return 'INSERT INTO ' . pa_table( 'no_such_table_s21' ) . ' (conversation_id) VALUES (' . $cid . ')';
	}
	return $query;
}
$wpdb->suppress_errors( true );
add_filter( 'query', 'pa_dur_fail_message_insert' );
$ins_result = $repo->add_message( $ins_cid, 'user', 'پیام با شکست درج' );
remove_filter( 'query', 'pa_dur_fail_message_insert' );
$wpdb->suppress_errors( false );
$ins_msgs = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $ins_cid ) );
pa_dur_assert( 0 === (int) $ins_result && 0 === $ins_msgs, 'add_message reports failure when INSERT fails' );

// 16. S2.1 failure injection: missing conversation returns 0.
$missing_result = $repo->add_message( 99999999, 'user', 'پیام بیهدف' );
pa_dur_assert( 0 === (int) $missing_result, 'add_message returns 0 for a missing conversation' );

// 17. S2.1 failure injection: START TRANSACTION / conditional DELETE /
// COMMIT failures must never report a successful prune.
function pa_dur_fail_transaction_step( $query ) {
	$mode = $GLOBALS['pa_dur_tx_mode'];
	$cid  = (int) $GLOBALS['pa_dur_tx_cid'];
	$hit  = false;
	if ( 'start' === $mode && 'START TRANSACTION' === $query ) { $hit = true; }
	if ( 'claim' === $mode && false !== strpos( $query, 'NOT EXISTS' ) && false !== strpos( $query, (string) $cid ) ) { $hit = true; }
	if ( 'commit' === $mode && 'COMMIT' === $query ) { $hit = true; }
	return $hit ? 'INVALID SQL ' . $mode : $query;
}
update_option( 'pa_retention_days', 1, false );
foreach ( array( 'start', 'claim', 'commit' ) as $mode ) {
	$t_cid = $repo->find_or_create( 'bale', 'bale:dur-tx-' . $mode, 0 );
	$repo->add_message( $t_cid, 'user', 'پیام تراکنش' );
	$repo->set_status( $t_cid, 'closed' );
	pa_dur_make_stale( $t_cid );
	$GLOBALS['pa_dur_tx_mode'] = $mode;
	$GLOBALS['pa_dur_tx_cid']  = (int) $t_cid;
		$wpdb->suppress_errors( true );
	add_filter( 'query', 'pa_dur_fail_transaction_step' );
	$tx_result = pa_prune();
	remove_filter( 'query', 'pa_dur_fail_transaction_step' );
	$wpdb->suppress_errors( false );
	$tx_alive = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $t_cid ) );
	pa_dur_assert( 1 === $tx_alive && 0 === (int) $tx_result['conversations'], 'prune ' . $mode . ' failure does not delete or report success' );
	pa_dur_cleanup_chat( 'bale:dur-tx-' . $mode );
}
delete_option( 'pa_retention_days' );
pa_dur_cleanup_chat( 'bale:dur-msg-updfail' );
pa_dur_cleanup_chat( 'bale:dur-msg-insfail' );

// 18. P1: the prune refuses the entire operation when one required table is
// not InnoDB. v1 deletes the conversation before its children, so a partial
// run on a non-transactional engine could orphan user messages/events.
// This section requires ALTER and must run only on the disposable CI database
// (MySQL 8.4); it is never run against a local 3306/3307 instance.
update_option( 'pa_retention_days', 1, false );
$eng_key = 'bale:dur-engine-refusal-' . wp_generate_password( 8, false, false );
$eng_cid = (int) $repo->find_or_create( 'bale', $eng_key, 0 );
$repo->add_message( $eng_cid, 'user', 'پیام آزمون موتور' );
$repo->audit( $eng_cid, 'dur_engine_refusal', array() );
$repo->set_status( $eng_cid, 'closed' );
pa_dur_make_stale( $eng_cid );

$eng_seed_conv   = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $eng_cid ) );
$eng_seed_msgs   = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $eng_cid ) );
$eng_seed_events = (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'events' ) . " WHERE conversation_id = %d", $eng_cid ) );
pa_dur_assert( $eng_cid > 0 && 1 === $eng_seed_conv && 1 === $eng_seed_msgs && 1 === $eng_seed_events, 'engine-refusal fixture seeded (conversation, message, event)' );

$eng_token = 'dur-engine-' . wp_generate_password( 12, false, false );
$eng_token_ok = false !== $wpdb->insert(
	pa_table( 'link_tokens' ),
	array( 'token_hash' => $eng_token, 'wp_user_id' => 0, 'expires_at' => '2000-01-01 00:00:00', 'used_at' => null, 'created_at' => '2000-01-01 00:00:00' ),
	array( '%s', '%d', '%s', '%s', '%s' )
);
$eng_update = 'dur-engine-' . wp_generate_password( 12, false, false );
$eng_update_ok = false !== $wpdb->insert(
	pa_table( 'processed_updates' ),
	array( 'provider' => 'bale', 'update_id' => $eng_update, 'created_at' => '2000-01-01 00:00:00' ),
	array( '%s', '%s', '%s' )
);
pa_dur_assert( $eng_token_ok && $eng_update_ok, 'engine-refusal fixture seeded (token, processed update)' );

$eng_user_result = wp_create_user( 'pa_engine_' . wp_generate_password( 6, false, false ), wp_generate_password( 12, false ), 'pa_engine_' . wp_generate_password( 6, false, false ) . '@example.com' );
$eng_user_id     = ( ! is_wp_error( $eng_user_result ) && (int) $eng_user_result > 1 ) ? (int) $eng_user_result : 0;
$eng_subject     = $eng_user_id > 1 ? (string) pa_privacy_subject_for_user( $eng_user_id, true ) : '';
$eng_map_before  = $eng_user_id > 1 ? (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'privacy_subjects' ) . " WHERE wp_user_id = %d", $eng_user_id ) ) : 0;
$eng_subject_ok  = $eng_user_id > 1 && '' !== $eng_subject && 1 === $eng_map_before;
pa_dur_assert( $eng_subject_ok, 'engine-refusal fixture seeded (privacy subject mapping)' );

$eng_engine_before = (string) $wpdb->get_var( $wpdb->prepare( "SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s", pa_table( 'messages' ) ) );
$eng_log_path      = WP_CONTENT_DIR . '/pa-prune-engine-refusal-' . wp_generate_password( 8, false, false ) . '.log';
$eng_prev_log      = ini_get( 'error_log' );
$eng_result        = null;
$eng_restore       = false;
try {
	pa_dur_assert( 0 === strcasecmp( $eng_engine_before, 'InnoDB' ), 'engine-refusal fixture starts on InnoDB' );
	$eng_alter = $wpdb->query( 'ALTER TABLE `' . pa_table( 'messages' ) . '` ENGINE=MyISAM' );
	pa_dur_assert( false !== $eng_alter, 'engine-refusal precondition: messages converted to MyISAM' );
	if ( false !== $eng_alter ) {
		ini_set( 'error_log', $eng_log_path );
		$eng_result = pa_prune();
		$eng_log    = is_file( $eng_log_path ) ? (string) file_get_contents( $eng_log_path ) : '';
		$eng_after  = array(
			'conversations' => (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'conversations' ) . " WHERE id = %d", $eng_cid ) ),
			'messages'      => (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'messages' ) . " WHERE conversation_id = %d", $eng_cid ) ),
			'events'        => (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'events' ) . " WHERE conversation_id = %d", $eng_cid ) ),
			'tokens'        => (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'link_tokens' ) . " WHERE token_hash = %s", $eng_token ) ),
			'updates'       => (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'processed_updates' ) . " WHERE provider = %s AND update_id = %s", 'bale', $eng_update ) ),
			'subjects'      => $eng_user_id > 1 ? (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM " . pa_table( 'privacy_subjects' ) . " WHERE wp_user_id = %d", $eng_user_id ) ) : 0,
		);
		$eng_zero = is_array( $eng_result )
			&& 0 === (int) $eng_result['tokens']
			&& 0 === (int) $eng_result['updates']
			&& 0 === (int) $eng_result['conversations']
			&& 0 === (int) $eng_result['messages']
			&& 0 === (int) $eng_result['events']
			&& 0 === (int) $eng_result['subjects']
			&& 0 === (int) $eng_result['backups'];
		pa_dur_assert( $eng_zero, 'non-InnoDB prune returns zero for every counter' );
		pa_dur_assert( 1 === $eng_after['conversations'] && 1 === $eng_after['messages'] && 1 === $eng_after['events'], 'non-InnoDB prune deletes no conversation/message/event' );
		pa_dur_assert( 1 === $eng_after['tokens'] && 1 === $eng_after['updates'], 'non-InnoDB prune deletes no token/update' );
		if ( $eng_subject_ok ) {
			pa_dur_assert( 1 === $eng_after['subjects'], 'non-InnoDB prune deletes no privacy subject mapping' );
		}
		pa_dur_assert( false !== stripos( $eng_log, 'retention prune refused' ) && false !== stripos( $eng_log, pa_table( 'messages' ) . '=myisam' ), 'non-InnoDB refusal diagnostic is observable' );
	}
} finally {
	ini_set( 'error_log', (string) $eng_prev_log );
	if ( is_file( $eng_log_path ) ) {
		@unlink( $eng_log_path );
	}
	$wpdb->query( 'ALTER TABLE `' . pa_table( 'messages' ) . '` ENGINE=InnoDB' );
	$eng_restore = 0 === strcasecmp(
		(string) $wpdb->get_var( $wpdb->prepare( "SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s", pa_table( 'messages' ) ) ),
		'InnoDB'
	);
}
pa_dur_assert( $eng_restore, 'messages table engine restored to InnoDB' );

pa_dur_cleanup_chat( $eng_key );
$wpdb->delete( pa_table( 'link_tokens' ), array( 'token_hash' => $eng_token ), array( '%s' ) );
$wpdb->delete( pa_table( 'processed_updates' ), array( 'provider' => 'bale', 'update_id' => $eng_update ), array( '%s', '%s' ) );
if ( $eng_user_id > 1 ) {
	$wpdb->delete( pa_table( 'privacy_subjects' ), array( 'wp_user_id' => $eng_user_id ), array( '%d' ) );
	wp_delete_user( $eng_user_id );
}
delete_option( 'pa_retention_days' );

// 19. P1.2: the message INSERT stores a real, non-zero created_at. The old
// five-format array mapped created_at to %d and silently wrote a zero date,
// which made recovery treat fresh messages as stale and defeated the
// recent-message retention guard.
$ts_key = 'bale:dur-created-' . wp_generate_password( 8, false, false );
$ts_cid = (int) $repo->find_or_create( 'bale', $ts_key, 0 );
$ts_before = current_time( 'mysql' );
$ts_id = (int) $repo->add_message( $ts_cid, 'user', 'پیام زمان‌دار' );
$ts_after = current_time( 'mysql' );
$ts_row = $wpdb->get_row(
	$wpdb->prepare(
		"SELECT conversation_id, role, text, meta, privacy_subject, created_at FROM " . pa_table( 'messages' ) . " WHERE id = %d",
		$ts_id
	),
	ARRAY_A
);
$ts_at = is_array( $ts_row ) ? (string) $ts_row['created_at'] : '';
pa_dur_assert( $ts_id > 0 && is_array( $ts_row ), 'timestamp fixture message inserted' );
pa_dur_assert(
	is_array( $ts_row )
	&& (int) $ts_row['conversation_id'] === $ts_cid
	&& 'user' === $ts_row['role']
	&& 'پیام زمان‌دار' === $ts_row['text']
	&& '' === (string) $ts_row['privacy_subject']
	&& null === $ts_row['meta'],
	'message INSERT keeps the existing column behavior'
);
pa_dur_assert(
	1 === preg_match( '/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/', $ts_at )
	&& '0000-00-00 00:00:00' !== $ts_at,
	'stored created_at is a valid non-zero datetime'
);
pa_dur_assert( $ts_at >= $ts_before && $ts_at <= $ts_after, 'stored created_at matches the insertion window' );
pa_dur_cleanup_chat( $ts_key );


WP_CLI::log( '' );
WP_CLI::log( 'RESULT: ' . $GLOBALS['pa_dur_pass'] . ' passed, ' . $GLOBALS['pa_dur_fail'] . ' failed.' );
exit( $GLOBALS['pa_dur_fail'] > 0 ? 1 : 0 );
