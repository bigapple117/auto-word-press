<?php
/**
 * Plugin Name: Jalcheck Preview (임시)
 * Description: 주소에 ?jc_preview=home-v2 를 붙였을 때만 홈 시안 CSS를 덧붙인다. 시안 확인이 끝나면 이 파일을 지운다.
 * 원본 CSS: auto-word-press/deploy/wp/preview/home-v2.css
 */
if (!defined('ABSPATH')) { exit; }
add_action('wp_head', static function (): void {
    if (($_GET['jc_preview'] ?? '') !== 'home-v2') { return; }
    $css = @file_get_contents(__DIR__ . '/jalcheck-preview-home-v2.css');
    if ($css) { echo "<style id=\"jc-preview\">\n" . $css . "</style>\n"; }
    echo "<meta name=\"robots\" content=\"noindex\">\n";
}, 99);
