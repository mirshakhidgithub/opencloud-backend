"""
E-mail about orders. Plain text, in Russian — the customers' language.

Every function here swallows its own failure: a notice is a courtesy, and a
broken SMTP server must not turn a recorded payment or an operator's decision
into a 500. Failures are logged with the order id so they can be resent by hand.
"""

import logging

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from .models import Order

logger = logging.getLogger('payments')


def _send(subject: str, body: str, recipients: list[str], order: Order) -> None:
    recipients = [r for r in recipients if r]
    if not recipients:
        return
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, recipients)
    except Exception:  # noqa: BLE001 - see module docstring
        logger.exception('order %s: notice "%s" not sent', order.pk, subject)


def _sum(order: Order) -> str:
    return f'{order.amount_tiyin // 100:,}'.replace(',', ' ') + f'.{order.amount_tiyin % 100:02d} сум'


def order_paid(order: Order) -> None:
    _send(
        f'Оплата заказа №{order.pk} получена',
        f'Мы получили оплату заказа №{order.pk} на сумму {_sum(order)}.\n\n'
        'Заказ передан на проверку. Как только администратор его одобрит, '
        'мы пришлём письмо с данными для входа в кабинет.\n\nOpenCloud',
        [order.email],
        order,
    )
    _send(
        f'[OpenCloud] Оплачен заказ №{order.pk} — ждёт решения',
        f'Заказ №{order.pk}, аккаунт «{order.account_name or "—"}», {order.email}, {_sum(order)}.\n'
        'Одобрите или отклоните его в админ-панели: раздел «Заказы».',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


def order_approved(order: Order) -> None:
    _send(
        f'Заказ №{order.pk} одобрен',
        f'Ваш заказ №{order.pk} одобрен. Мы готовим облачный аккаунт «{order.account_name}» — '
        'когда он будет готов, придёт отдельное письмо со ссылкой для входа.\n\nOpenCloud',
        [order.email],
        order,
    )


def order_rejected(order: Order) -> None:
    reason = f'\n\nПричина: {order.reject_reason}' if order.reject_reason else ''
    _send(
        f'Заказ №{order.pk} отклонён',
        f'К сожалению, заказ №{order.pk} отклонён.{reason}\n\n'
        f'Оплата {_sum(order)} будет возвращена на карту, с которой она была сделана. '
        'Срок зачисления зависит от банка.\n\nOpenCloud',
        [order.email],
        order,
    )


def account_ready(order: Order, *, invited: bool) -> None:
    login_url = f'{settings.FRONTEND_BASE_URL.rstrip("/")}/login'
    password_line = (
        'Чтобы задать пароль, перейдите по ссылке из отдельного письма «Сброс пароля».'
        if invited
        else 'Чтобы задать пароль, нажмите «Забыли пароль?» на странице входа.'
    )
    _send(
        'Ваш облачный аккаунт OpenCloud готов',
        f'Аккаунт создан.\n\n'
        f'Вход: {login_url}\n'
        f'Аккаунт: {order.account_name}\n'
        f'Пользователь: {order.zadara_username}\n\n'
        f'{password_line}\n\nOpenCloud',
        [order.email],
        order,
    )


def provisioning_failed(order: Order) -> None:
    _send(
        f'[OpenCloud] Не удалось создать аккаунт по заказу №{order.pk}',
        f'Заказ №{order.pk}, аккаунт «{order.account_name}».\n'
        f'Ошибка: {order.provision_error}\n\n'
        'Исправьте причину и повторите создание в админ-панели (заказ → «Повторить»).',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


def elastic_ips_over(order: Order, *, used: int, paid: int) -> None:
    _send(
        f'[OpenCloud] Аккаунт «{order.account_name}» держит больше Elastic IP, чем оплатил',
        f'Заказ №{order.pk}, аккаунт «{order.account_name}».\n'
        f'Elastic IP: используется {used}, оплачено {paid}.\n\n'
        'В облаке нет квоты на Elastic IP, поэтому лишние адреса не блокируются. '
        'Свяжитесь с клиентом: пусть освободит лишние адреса или докупит их.',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


# -- Paid time --------------------------------------------------------------- #


def _date(moment) -> str:
    from .subscriptions import LOCAL

    return timezone.localtime(moment, LOCAL).strftime('%d.%m.%Y')


def _billing_url() -> str:
    return f'{settings.FRONTEND_BASE_URL.rstrip("/")}/console/billing'


def renewal_applied(order: Order, subscription, *, was_overdue: bool) -> None:
    debt = ' Задолженность за прошедшие дни погашена.' if was_overdue else ''
    _send(
        f'Оплата {_sum(order)} получена — аккаунт «{subscription.account_name}» оплачен до {_date(subscription.paid_until)}',
        f'Мы получили оплату заказа №{order.pk} на сумму {_sum(order)} за {order.months} мес.{debt}\n\n'
        f'Аккаунт «{subscription.account_name}» оплачен до {_date(subscription.paid_until)}.\n\nOpenCloud',
        [subscription.email],
        order,
    )
    _send(
        f'[OpenCloud] «{subscription.account_name}» продлил на {order.months} мес. — {_sum(order)}',
        f'Заказ №{order.pk} ({order.get_method_display()}), аккаунт «{subscription.account_name}».\n'
        f'Оплачено до {_date(subscription.paid_until)}.{debt}',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


def subscription_ending(subscription, *, days: int) -> None:
    when = 'сегодня' if days == 0 else f'через {days} дн. ({_date(subscription.paid_until)})'
    _send(
        f'Оплаченный период аккаунта «{subscription.account_name}» заканчивается {when}',
        f'Аккаунт «{subscription.account_name}» оплачен до {_date(subscription.paid_until)}.\n\n'
        f'Продлить можно в кабинете: {_billing_url()}\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )


def subscription_lapsed(subscription) -> None:
    applicant = subscription.applicant
    _send(
        f'Аккаунт «{subscription.account_name}» не оплачен',
        f'Оплаченный период аккаунта «{subscription.account_name}» закончился {_date(subscription.paid_until)}. '
        'Пока аккаунт работает, но время с этой даты идёт в долг.\n\n'
        f'Оплатить можно в кабинете: {_billing_url()}\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )
    kind = 'физлицо' if applicant.is_individual else 'организация'
    _send(
        f'[OpenCloud] «{subscription.account_name}» не продлён ({kind})',
        f'Аккаунт «{subscription.account_name}» ({kind}, {subscription.email}) оплачен до '
        f'{_date(subscription.paid_until)} и не продлён.',
        list(settings.ORDER_NOTIFY_EMAILS),
        subscription.origin,
    )
