"""Тесты авторизации, ролей и безопасности."""
from __future__ import annotations

from app.extensions import db
from app.models import User
from app.security import decrypt_text, encrypt_text, hash_password, verify_password


def test_anonymous_sees_only_login(client):
    response = client.get("/assets", follow_redirects=False)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    login = client.get("/login")
    assert login.status_code == 200
    text = login.get_data(as_text=True)
    assert "Вход в систему" in text
    assert "Доступ к функциям системы возможен только после авторизации" in text


def test_wrong_password_rejected(client):
    response = client.post(
        "/login", data={"email": "engineer@storage.local", "password": "wrong-password"}
    )
    assert response.status_code == 401
    assert "Неверная электронная почта или пароль" in response.get_data(as_text=True)


def test_engineer_can_open_registry(engineer):
    response = engineer.get("/assets")
    assert response.status_code == 200
    assert "Реестр оборудования" in response.get_data(as_text=True)


def test_engineer_cannot_manage_users(engineer):
    response = engineer.get("/admin/users", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_admin_can_manage_users(admin):
    response = admin.get("/admin/users")
    assert response.status_code == 200
    assert "Пользователи и роли" in response.get_data(as_text=True)


def test_password_hashed_with_salt(app):
    with app.app_context():
        user = User.query.filter_by(email="engineer@storage.local").first()
        assert user.password_hash != "Engineer123!"
        assert user.password_hash.startswith("pbkdf2:sha256")
        assert verify_password(user.password_hash, "Engineer123!")
        assert not verify_password(user.password_hash, "wrong")


def test_fernet_encryption_roundtrip(app):
    with app.app_context():
        token = encrypt_text("+7 (999) 000-00-00")
        assert token and "+7" not in token
        assert decrypt_text(token) == "+7 (999) 000-00-00"
        assert encrypt_text("") is None


def test_password_hash_is_salted(app):
    first = hash_password("same-password")
    second = hash_password("same-password")
    assert first != second  # соль различается
    assert verify_password(first, "same-password")


def test_404_page(client):
    response = client.get("/definitely-not-existing-page")
    assert response.status_code == 404
    assert "Страница не найдена" in response.get_data(as_text=True)
