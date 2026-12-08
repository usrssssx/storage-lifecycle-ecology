"""Расширения Flask, инициализируемые в фабрике приложения."""
from __future__ import annotations

from flask_login import LoginManager
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect

db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()

login_manager.login_view = "auth.login"
login_manager.login_message = "Для доступа к системе необходимо войти."
login_manager.login_message_category = "warning"
