<?php
/**
 * Plugin Name: Jalcheck IndexNow (네이버·빙 자동 알림)
 * Description: 글이 발행·수정·내려갈 때 그 주소를 IndexNow로 네이버와 빙에 알린다.
 *              로봇이 우연히 찾아오기를 기다리지 않게 하기 위함(2026-12-03, 네이버 수집이 홈·사이트맵에 머물러 있었음).
 * 원본: auto-word-press/deploy/wp/mu-plugins/jalcheck-indexnow.php (서버의 wp-content/mu-plugins/에 복사해 사용)
 *
 * - 확인 키: 옵션 jalcheck_indexnow_key(처음 보낼 때 자동 생성). 공개되는 값이라 비밀 아님.
 *   https://<사이트>/<키>.txt 로 키를 그대로 보여 준다(실제 파일 없이 워드프레스가 응답).
 * - 보내기: 요청 처리 중에는 주소만 대기열(옵션 jalcheck_indexnow_queue)에 넣고,
 *   wp-cron 한 번짜리 작업 하나가 모아서 보낸다(발행 속도에 영향 없음).
 * - 마지막 결과: 옵션 jalcheck_indexnow_last(시각·주소·엔진별 응답 코드). 200/202면 정상 접수.
 */

if (!defined('ABSPATH')) {
    exit;
}

const JALCHECK_INDEXNOW_ENDPOINTS = [
    'naver' => 'https://searchadvisor.naver.com/indexnow',
    'bing'  => 'https://www.bing.com/indexnow',
];

function jalcheck_indexnow_key(bool $create = true): string {
    $key = (string) get_option('jalcheck_indexnow_key', '');
    if ($create && !preg_match('/^[a-f0-9]{32}$/', $key)) {
        // 동시에 처음 만들 때 서로 덮어쓰지 않도록 add_option(이미 있으면 실패) 후 다시 읽는다.
        add_option('jalcheck_indexnow_key', bin2hex(random_bytes(16)), '', false);
        wp_cache_delete('jalcheck_indexnow_key', 'options');
        $key = (string) get_option('jalcheck_indexnow_key', '');
    }
    return $key;
}

/** /<키>.txt 요청에 키를 글자 그대로 응답한다(여기서는 키를 만들지 않는다). */
add_action('parse_request', function () {
    $path = (string) wp_parse_url($_SERVER['REQUEST_URI'] ?? '', PHP_URL_PATH);
    if (!preg_match('#^/([a-f0-9]{32})\.txt$#', $path, $m)) {
        return;
    }
    $key = jalcheck_indexnow_key(false);
    if ($key === '' || !hash_equals($key, $m[1])) {
        return; // 다른 주소면 원래대로 404
    }
    status_header(200);
    header('Content-Type: text/plain; charset=utf-8');
    header('X-Robots-Tag: noindex');
    echo $key;
    exit;
}, 0);

/** 공개 때의 주소. 휴지통 글은 slug에 __trashed가 붙고(길면 잘림) 원래 slug는 _wp_desired_post_slug에 있다. */
function jalcheck_indexnow_public_url(WP_Post $post): string {
    $clone = clone $post;
    $desired = (string) get_post_meta($post->ID, '_wp_desired_post_slug', true);
    $slug = $desired !== '' ? $desired : preg_replace('/__trashed(-\d+)?$/', '', (string) $post->post_name);
    if ($slug === '') {
        return '';
    }
    $clone->post_status = 'publish';
    $clone->post_name = $slug;
    $url = (string) get_permalink($clone);
    return str_contains($url, '?') ? '' : $url;
}

function jalcheck_indexnow_enqueue(string $url, bool $force): void {
    if ($url === '') {
        return;
    }
    // 자동 발행은 한 글을 여러 요청에 걸쳐 고치므로, 공개 글 수정은 10분에 한 번만 보낸다.
    // 발행·내림(상태가 바뀐 경우)은 항상 보낸다.
    $t = 'jc_indexnow_' . md5($url);
    if (!$force && get_transient($t)) {
        return;
    }
    set_transient($t, 1, 10 * MINUTE_IN_SECONDS);
    $GLOBALS['jalcheck_indexnow_urls'][$url] = true;
}

add_action('transition_post_status', function (string $new, string $old, $post) {
    if (!($post instanceof WP_Post) || $post->post_type !== 'post') {
        return;
    }
    if (wp_is_post_revision($post) || wp_is_post_autosave($post)) {
        return;
    }
    if ($new !== 'publish' && $old !== 'publish') {
        return; // 임시 글끼리의 변화는 검색과 무관
    }
    if ($new === 'publish' && $post->post_password !== '') {
        return; // 비밀번호 글의 발행·수정은 알리지 않음(검색에 나올 글이 아님)
    }
    jalcheck_indexnow_enqueue(jalcheck_indexnow_public_url($post), $new !== $old);
}, 10, 3);

/** 휴지통을 거치지 않고 바로 영구 삭제되는 공개 글. */
add_action('before_delete_post', function (int $id, $post = null) {
    $post = $post instanceof WP_Post ? $post : get_post($id);
    if ($post instanceof WP_Post && $post->post_type === 'post' && $post->post_status === 'publish') {
        jalcheck_indexnow_enqueue(jalcheck_indexnow_public_url($post), true);
    }
}, 10, 2);

add_action('shutdown', function () {
    $urls = array_keys($GLOBALS['jalcheck_indexnow_urls'] ?? []);
    if (!$urls) {
        return;
    }
    $queue = (array) get_option('jalcheck_indexnow_queue', []);
    update_option('jalcheck_indexnow_queue', array_values(array_unique(array_merge($queue, $urls))), false);
    if (!wp_next_scheduled('jalcheck_indexnow_send')) {
        wp_schedule_single_event(time(), 'jalcheck_indexnow_send');
    }
});

/** 대기열을 비우며 보낸다. $urls를 직접 주면 대기열과 무관하게 그 주소만 보낸다(처음 전체 알림용). */
add_action('jalcheck_indexnow_send', function ($urls = null) {
    if (!is_array($urls)) {
        $urls = (array) get_option('jalcheck_indexnow_queue', []);
        update_option('jalcheck_indexnow_queue', [], false);
    }
    $urls = array_values(array_unique(array_filter($urls)));
    if (!$urls) {
        return;
    }
    $key = jalcheck_indexnow_key();
    $body = wp_json_encode([
        'host'        => (string) wp_parse_url(home_url('/'), PHP_URL_HOST),
        'key'         => $key,
        'keyLocation' => home_url('/' . $key . '.txt'),
        'urlList'     => array_slice($urls, 0, 10000),
    ]);
    $result = ['time' => gmdate('c'), 'urls' => $urls];
    foreach (JALCHECK_INDEXNOW_ENDPOINTS as $name => $endpoint) {
        $res = wp_remote_post($endpoint, [
            'headers' => ['Content-Type' => 'application/json; charset=utf-8'],
            'body'    => $body,
            'timeout' => 10,
        ]);
        $result[$name] = is_wp_error($res) ? 'error: ' . $res->get_error_message()
                                           : wp_remote_retrieve_response_code($res);
    }
    update_option('jalcheck_indexnow_last', $result, false);
});
