<?php
session_start();

// 1. ตั้งค่าเชื่อมต่อฐานข้อมูล MySQL
$host = 'localhost';
$dbname = 'your_database_name';
$username = 'your_db_username';
$password = 'your_db_password';

try {
    $pdo = new PDO("mysql:host=$host;dbname=$dbname;charset=utf8mb4", $username, $password, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
    ]);
} catch (PDOException $e) {
    die("เชื่อมต่อฐานข้อมูลไม่สำเร็จ: " . $e->getMessage());
}

$error_msg = '';
$success_msg = '';

// ----------------------------------------------------
// 2. จัดการระบบ LOGOUT
// ----------------------------------------------------
if (isset($_GET['action']) && $_GET['action'] === 'logout') {
    session_destroy();
    header("Location: " . $_SERVER['PHP_SELF']);
    exit();
}

// ----------------------------------------------------
// 3. จัดการระบบ LOGIN
// ----------------------------------------------------
if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['action_login'])) {
    $input_username = trim($_POST['username']);
    $input_password = trim($_POST['password']);

    if (!empty($input_username) && !empty($input_password)) {
        // ค้นหาพนักงานจากตาราง employees
        $stmt = $pdo->prepare("SELECT * FROM employees WHERE username = :username LIMIT 1");
        $stmt->execute(['username' => $input_username]);
        $emp = $stmt->fetch();

        // ตรวจสอบ Password และสถานะพนักงาน (อนุญาตเฉพาะ 'ทดลองงาน' และ 'พนักงานประจำ')
        if ($emp && password_verify($input_password, $emp['password'])) {
            $allowed_statuses = ['ทดลองงาน', 'พนักงานประจำ'];
            
            if (in_array($emp['employee_status'], $allowed_statuses)) {
                $_SESSION['emp_id'] = $emp['id'];
                $_SESSION['candidate_id'] = $emp['candidate_id'];
                header("Location: " . $_SERVER['PHP_SELF']);
                exit();
            } else {
                $error_msg = "สถานะพนักงานของคุณ (" . htmlspecialchars($emp['employee_status']) . ") ไม่ได้รับสิทธิ์เข้าใช้งานระบบนี้";
            }
        } else {
            $error_msg = "ชื่อผู้ใช้งานหรือรหัสผ่านไม่ถูกต้อง";
        }
    } else {
        $error_msg = "กรุณากรอกชื่อผู้ใช้งานและรหัสผ่าน";
    }
}

// ----------------------------------------------------
// 4. จัดการอัปเดตข้อมูล (DIRECT UPDATE)
// ----------------------------------------------------
if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['action_update']) && isset($_SESSION['emp_id'])) {
    $candidate_id = $_SESSION['candidate_id'];
    $emp_id = $_SESSION['emp_id'];

    // ดึงค่าฟิลด์ที่อนุญาตให้แก้ไข
    $phone = trim($_POST['phone']);
    $email = trim($_POST['email']);
    $address = trim($_POST['address']);
    $emergency_contact_name = trim($_POST['emergency_contact_name']);
    $emergency_contact_phone = trim($_POST['emergency_contact_phone']);
    $bank_name = trim($_POST['bank_name']);
    $bank_account_no = trim($_POST['bank_account_no']);
    $new_password = trim($_POST['new_password']);

    try {
        $pdo->beginTransaction();

        // 1) อัปเดตตาราง candidates (ข้อมูลติดต่อ)
        $stmt1 = $pdo->prepare("
            UPDATE candidates 
            SET phone = :phone, email = :email, address = :address 
            WHERE id = :candidate_id
        ");
        $stmt1->execute([
            'phone' => $phone,
            'email' => $email,
            'address' => $address,
            'candidate_id' => $candidate_id
        ]);

        // 2) อัปเดตตาราง candidate_onboardings (ข้อมูลฉุกเฉิน / ธนาคาร)
        $stmt2 = $pdo->prepare("
            UPDATE candidate_onboardings 
            SET emergency_contact_name = :emergency_contact_name,
                emergency_contact_phone = :emergency_contact_phone,
                bank_name = :bank_name,
                bank_account_no = :bank_account_no
            WHERE candidate_id = :candidate_id
        ");
        $stmt2->execute([
            'emergency_contact_name' => $emergency_contact_name,
            'emergency_contact_phone' => $emergency_contact_phone,
            'bank_name' => $bank_name,
            'bank_account_no' => $bank_account_no,
            'candidate_id' => $candidate_id
        ]);

        // 3) กรณีพนักงานต้องการเปลี่ยนรหัสผ่านใหม่
        if (!empty($new_password)) {
            $hashed_password = password_hash($new_password, PASSWORD_BCRYPT);
            $stmt3 = $pdo->prepare("UPDATE employees SET password = :password WHERE id = :emp_id");
            $stmt3->execute([
                'password' => $hashed_password,
                'emp_id' => $emp_id
            ]);
        }

        $pdo->commit();
        $success_msg = "บันทึกข้อมูลส่วนตัวเรียบร้อยแล้ว!";
    } catch (Exception $e) {
        $pdo->rollBack();
        $error_msg = "เกิดข้อผิดพลาดในการบันทึกข้อมูล: " . $e->getMessage();
    }
}

// ----------------------------------------------------
// 5. ดึงข้อมูลพนักงานมาแสดงผล (ถ้าเข้าสู่ระบบแล้ว)
// ----------------------------------------------------
$user_data = null;
if (isset($_SESSION['emp_id'])) {
    $stmt = $pdo->prepare("
        SELECT 
            e.employee_code, e.employee_status, e.position,
            c.id_card, c.first_name, c.last_name, c.phone, c.email, c.address,
            co.emergency_contact_name, co.emergency_contact_phone, co.bank_name, co.bank_account_no
        FROM employees e
        INNER JOIN candidates c ON e.candidate_id = c.id
        LEFT JOIN candidate_onboardings co ON c.id = co.candidate_id
        WHERE e.id = :emp_id LIMIT 1
    ");
    $stmt->execute(['emp_id' => $_SESSION['emp_id']]);
    $user_data = $stmt->fetch();
}
?>

<!DOCTYPE html>
<html lang="th">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>ระบบแก้ไขข้อมูลส่วนตัวพนักงาน</title>
    <!-- Bootstrap 5 CSS -->
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background-color: #f4f6f9; font-family: 'Prompt', sans-serif; }
        .card-custom { border-radius: 12px; border: none; box-shadow: 0 4px 12px rgba(0,0,0,0.08); }
        .readonly-field { background-color: #e9ecef !important; cursor: not-allowed; }
    </style>
</head>
<body>

<div class="container py-5">
    
    <?php if (!isset($_SESSION['emp_id'])): ?>
        <!-- ==================== หน้าเข้าสู่ระบบ (LOGIN FORM) ==================== -->
        <div class="row justify-content-center">
            <div class="col-md-5">
                <div class="card card-custom p-4">
                    <h3 class="text-center fw-bold text-primary mb-4">เข้าสู่ระบบพนักงาน</h3>

                    <?php if ($error_msg): ?>
                        <div class="alert alert-danger py-2"><?= htmlspecialchars($error_msg) ?></div>
                    <?php endif; ?>

                    <form method="POST">
                        <input type="hidden" name="action_login" value="1">
                        <div class="mb-3">
                            <label class="form-label">ชื่อผู้ใช้งาน (Username)</label>
                            <input type="text" name="username" class="form-control" required placeholder="กรอก Username">
                        </div>
                        <div class="mb-3">
                            <label class="form-label">รหัสผ่าน (Password)</label>
                            <input type="password" name="password" class="form-control" required placeholder="กรอก Password">
                        </div>
                        <button type="submit" class="btn btn-primary w-100 py-2 fw-bold">เข้าสู่ระบบ</button>
                    </form>
                </div>
            </div>
        </div>

    <?php else: ?>
        <!-- ==================== หน้าแก้ไขข้อมูลส่วนตัว (EDIT PROFILE FORM) ==================== -->
        <div class="row justify-content-center">
            <div class="col-lg-8">
                <div class="d-flex justify-content-between align-items-center mb-4">
                    <h3 class="fw-bold m-0">แก้ไขข้อมูลส่วนตัว</h3>
                    <a href="?action=logout" class="btn btn-outline-danger btn-sm">ออกจากระบบ</a>
                </div>

                <?php if ($success_msg): ?>
                    <div class="alert alert-success alert-dismissible fade show" role="alert">
                        <?= htmlspecialchars($success_msg) ?>
                        <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                    </div>
                <?php endif; ?>

                <?php if ($error_msg): ?>
                    <div class="alert alert-danger alert-dismissible fade show" role="alert">
                        <?= htmlspecialchars($error_msg) ?>
                        <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                    </div>
                <?php endif; ?>

                <form method="POST">
                    <input type="hidden" name="action_update" value="1">

                    <!-- Section 1: ข้อมูลล็อก Read-only -->
                    <div class="card card-custom p-4 mb-4">
                        <h5 class="fw-bold text-secondary mb-3">🔒 ข้อมูลทั่วไป (ไม่สามารถแก้ไขได้)</h5>
                        <div class="row g-3">
                            <div class="col-md-4">
                                <label class="form-label">รหัสพนักงาน</label>
                                <input type="text" class="form-control readonly-field" value="<?= htmlspecialchars($user_data['employee_code'] ?? '-') ?>" readonly>
                            </div>
                            <div class="col-md-4">
                                <label class="form-label">ชื่อ-นามสกุล</label>
                                <input type="text" class="form-control readonly-field" value="<?= htmlspecialchars(($user_data['first_name'] ?? '') . ' ' . ($user_data['last_name'] ?? '')) ?>" readonly>
                            </div>
                            <div class="col-md-4">
                                <label class="form-label">สถานะพนักงาน</label>
                                <input type="text" class="form-control readonly-field" value="<?= htmlspecialchars($user_data['employee_status'] ?? '-') ?>" readonly>
                            </div>
                            <div class="col-md-6">
                                <label class="form-label">ตำแหน่งงาน</label>
                                <input type="text" class="form-control readonly-field" value="<?= htmlspecialchars($user_data['position'] ?? '-') ?>" readonly>
                            </div>
                            <div class="col-md-6">
                                <label class="form-label">เลขบัตรประชาชน</label>
                                <input type="text" class="form-control readonly-field" value="<?= htmlspecialchars($user_data['id_card'] ?? '-') ?>" readonly>
                            </div>
                        </div>
                    </div>

                    <!-- Section 2: ข้อมูลติดต่อที่แก้ไขได้ -->
                    <div class="card card-custom p-4 mb-4">
                        <h5 class="fw-bold text-primary mb-3">✏️ ข้อมูลการติดต่อ</h5>
                        <div class="row g-3">
                            <div class="col-md-6">
                                <label class="form-label">เบอร์โทรศัพท์</label>
                                <input type="text" name="phone" class="form-control" value="<?= htmlspecialchars($user_data['phone'] ?? '') ?>" required>
                            </div>
                            <div class="col-md-6">
                                <label class="form-label">อีเมล</label>
                                <input type="email" name="email" class="form-control" value="<?= htmlspecialchars($user_data['email'] ?? '') ?>" required>
                            </div>
                            <div class="col-12">
                                <label class="form-label">ที่อยู่ปัจจุบัน</label>
                                <textarea name="address" class="form-control" rows="2" required><?= htmlspecialchars($user_data['address'] ?? '') ?></textarea>
                            </div>
                        </div>
                    </div>

                    <!-- Section 3: ข้อมูลฉุกเฉินและธนาคาร -->
                    <div class="card card-custom p-4 mb-4">
                        <h5 class="fw-bold text-primary mb-3">✏️ ข้อมูลผู้ติดต่อฉุกเฉิน & บัญชีธนาคาร</h5>
                        <div class="row g-3">
                            <div class="col-md-6">
                                <label class="form-label">ชื่อ-นามสกุล ผู้ติดต่อฉุกเฉิน</label>
                                <input type="text" name="emergency_contact_name" class="form-control" value="<?= htmlspecialchars($user_data['emergency_contact_name'] ?? '') ?>" required>
                            </div>
                            <div class="col-md-6">
                                <label class="form-label">เบอร์โทร ผู้ติดต่อฉุกเฉิน</label>
                                <input type="text" name="emergency_contact_phone" class="form-control" value="<?= htmlspecialchars($user_data['emergency_contact_phone'] ?? '') ?>" required>
                            </div>
                            <div class="col-md-6">
                                <label class="form-label">ธนาคาร</label>
                                <input type="text" name="bank_name" class="form-control" value="<?= htmlspecialchars($user_data['bank_name'] ?? '') ?>" required>
                            </div>
                            <div class="col-md-6">
                                <label class="form-label">เลขที่บัญชีธนาคาร</label>
                                <input type="text" name="bank_account_no" class="form-control" value="<?= htmlspecialchars($user_data['bank_account_no'] ?? '') ?>" required>
                            </div>
                        </div>
                    </div>

                    <!-- Section 4: เปลี่ยนรหัสผ่าน (ระบุเมื่อต้องการเปลี่ยน) -->
                    <div class="card card-custom p-4 mb-4">
                        <h5 class="fw-bold text-warning mb-3">🔑 เปลี่ยนรหัสผ่านเข้าใช้งาน (หากต้องการ)</h5>
                        <div class="row g-3">
                            <div class="col-md-12">
                                <label class="form-label">รหัสผ่านใหม่ (หากไม่ต้องการเปลี่ยน ให้เว้นว่างไว้)</label>
                                <input type="password" name="new_password" class="form-control" placeholder="กรอกรหัสผ่านใหม่">
                            </div>
                        </div>
                    </div>

                    <div class="text-end">
                        <button type="submit" class="btn btn-success btn-lg px-5 fw-bold">บันทึกการเปลี่ยนแปลง</button>
                    </div>
                </form>
            </div>
        </div>
    <?php endif; ?>

</div>

<script href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>