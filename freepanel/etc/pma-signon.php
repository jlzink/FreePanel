<?php
// Exchanges a single-use token from the panel for a phpMyAdmin session.
$t = isset($_GET['t']) && is_string($_GET['t']) ? $_GET['t'] : '';
$f = '/var/lib/freepanel-sso/' . hash('sha256', $t);
$d = $t !== '' && is_file($f) ? json_decode(file_get_contents($f), true) : null;
if ($d) { unlink($f); }
if (!$d || $d['exp'] < time()) { http_response_code(403); header('Content-Type: text/plain'); exit("This link has expired. Open phpMyAdmin from the panel again.\n"); }
session_set_cookie_params(['path' => '/phpmyadmin/', 'secure' => true, 'httponly' => true, 'samesite' => 'Lax']);
session_name('FreepanelSignon'); session_start(); session_regenerate_id(true);
$_SESSION['PMA_single_signon_user'] = $d['user'];
$_SESSION['PMA_single_signon_password'] = $d['password'];
$_SESSION['PMA_single_signon_host'] = 'localhost';
session_write_close();
header('Referrer-Policy: no-referrer'); header('Location: /phpmyadmin/index.php?server=2');
