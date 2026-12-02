<?php
/**
 * Plugin Name: Jalcheck Theme (글꼴·댓글)
 * Description: 사이트 글꼴(IBM Plex Sans KR, SIL OFL)을 구글 폰트에서 불러오고, 댓글·핑백을 모든 글에서 닫는다.
 *              글 데이터(댓글 설정값)는 바꾸지 않고 화면·접수만 막는다. 이 파일을 지우면 원래대로 돌아간다.
 * 원본: auto-word-press/deploy/wp/mu-plugins/jalcheck-theme.php (서버의 wp-content/mu-plugins/에 복사해 사용)
 * 글꼴 적용 규칙(font-family)은 deploy/wp/jc-site.css에 있다.
 */

if (!defined('ABSPATH')) {
    exit;
}

const JALCHECK_FONT_URL = 'https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+KR:wght@400;500;600;700&display=swap';

add_action('wp_enqueue_scripts', static function (): void {
    if (!apply_filters('jalcheck_theme_font', true)) {
        return;
    }
    wp_enqueue_style('jalcheck-font', JALCHECK_FONT_URL, [], null);
});

/** 글꼴 서버에 미리 연결해 첫 화면 지연을 줄인다 */
add_filter('wp_resource_hints', static function (array $urls, string $type): array {
    if ($type === 'preconnect' && apply_filters('jalcheck_theme_font', true)) {
        $urls[] = 'https://fonts.googleapis.com';
        $urls[] = ['href' => 'https://fonts.gstatic.com', 'crossorigin' => 'anonymous'];
    }
    return $urls;
}, 10, 2);

/** 댓글·핑백 닫기: 입력란이 안 보이고, 직접 보내도 접수되지 않는다 */
add_filter('comments_open', '__return_false', 20);
add_filter('pings_open', '__return_false', 20);
add_filter('comments_array', static function ($comments) {
    return is_admin() ? $comments : [];
}, 20);

/**
 * 머리말 분류 메뉴에서 지금 보는 분류를 표시한다(분류 페이지, 또는 글의 첫 분류).
 * 메뉴 링크가 '직접 입력 주소'라 워드프레스가 현재 위치를 몰라서 여기서 class를 붙인다.
 * 휴대폰에서 메뉴가 옆으로 넘치면, 표시된 분류가 화면 안에 보이게 메뉴 목록(ul)만 옆으로 민다(페이지는 안 움직임).
 */
function jalcheck_current_category_slug(): string {
    if (is_category()) {
        $term = get_queried_object();
        return $term instanceof WP_Term ? $term->slug : '';
    }
    if (is_singular('post')) {
        $cats = get_the_category(get_queried_object_id());
        return $cats ? $cats[0]->slug : '';
    }
    return '';
}

add_filter('render_block_core/navigation-link', static function (string $html, array $block): string {
    $slug = jalcheck_current_category_slug();
    $url = $block['attrs']['url'] ?? '';
    if ($slug === '' || $url !== '/category/' . $slug . '/') {
        return $html;
    }
    $html = preg_replace('/class="wp-block-navigation-item /', 'class="wp-block-navigation-item current-menu-item ', $html, 1);
    if (is_category()) {
        $html = preg_replace('/<a class="wp-block-navigation-item__content"/', '<a aria-current="page" class="wp-block-navigation-item__content"', $html, 1);
    }
    return $html;
}, 10, 2);

add_action('wp_footer', static function (): void {
    if (jalcheck_current_category_slug() === '') {
        return;
    }
    echo "<script>(function(){var n=document.querySelector('.jc-head-nav .wp-block-navigation__container'),c=n&&n.querySelector('.current-menu-item');"
        . "if(!n||!c||n.scrollWidth<=n.clientWidth)return;"
        . "var l=c.getBoundingClientRect().left-n.getBoundingClientRect().left+n.scrollLeft;"
        . "if(l+c.offsetWidth>n.scrollLeft+n.clientWidth-40)n.scrollLeft=l-24;})();</script>\n";
});
