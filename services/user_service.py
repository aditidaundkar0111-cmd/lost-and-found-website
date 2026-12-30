from models import User
from database import db


def get_user_by_email(email):
    return User.query.filter_by(email=email).first()

def create_user(name, email, password, *, email_verified=False):
    user = User(
        name=name,
        email=email,
        password=password,
        email_verified=email_verified,
    )

    db.session.add(user)
    db.session.commit()

    return user
