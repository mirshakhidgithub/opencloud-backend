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


def _tiyin(amount: int) -> str:
    sign = '−' if amount < 0 else ''
    amount = abs(amount)

    return sign + f'{amount // 100:,}'.replace(',', ' ') + f'.{amount % 100:02d} сум'


def _standing(subscription) -> str:
    if subscription.balance_tiyin < 0:
        return f'Баланс: {_tiyin(subscription.balance_tiyin)} — это долг, пополните баланс.'

    return f'Баланс: {_tiyin(subscription.balance_tiyin)}, его хватит до {_date(subscription.paid_until)}.'


def topup_applied(order: Order, subscription, *, was_in_debt: bool) -> None:
    debt = ' Сначала из неё погашен долг.' if was_in_debt else ''
    _send(
        f'Баланс аккаунта «{subscription.account_name}» пополнен на {_sum(order)}',
        f'Мы получили оплату заказа №{order.pk} на сумму {_sum(order)}.{debt}\n\n'
        f'{_standing(subscription)}\n'
        'Каждый день с баланса списывается стоимость дня по вашим текущим лимитам.\n\nOpenCloud',
        [subscription.email],
        order,
    )
    _send(
        f'[OpenCloud] «{subscription.account_name}» пополнил баланс на {_sum(order)}',
        f'Заказ №{order.pk} ({order.get_method_display()}), аккаунт «{subscription.account_name}».\n'
        f'{_standing(subscription)}',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


def subscription_ending(subscription, *, days: int) -> None:
    when = 'сегодня' if days == 0 else f'через {days} дн. ({_date(subscription.paid_until)})'
    _send(
        f'Баланс аккаунта «{subscription.account_name}» заканчивается {when}',
        f'{_standing(subscription)}\n\n'
        f'Пополнить можно в кабинете: {_billing_url()}\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )


def _suspension_warning(subscription) -> str:
    if not subscription.applicant.is_individual or not settings.SUBSCRIPTION_AUTO_SUSPEND:
        return ''
    from .suspension import grace_ends

    ends = grace_ends(subscription)
    if ends is None:
        return ''

    return (
        f'Если долг не будет погашен до {_date(ends)}, аккаунт будет приостановлен: виртуальные машины '
        'остановятся, а вход в облако будет закрыт до оплаты.\n\n'
    )


def subscription_lapsed(subscription) -> None:
    applicant = subscription.applicant
    _send(
        f'Аккаунт «{subscription.account_name}» не оплачен',
        f'Баланс аккаунта «{subscription.account_name}» закончился {_date(subscription.paid_until)}. '
        'Пока аккаунт работает, но каждый день с этой даты идёт в долг.\n\n'
        f'{_suspension_warning(subscription)}'
        f'Пополнить баланс можно в кабинете: {_billing_url()}\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )
    kind = 'физлицо' if applicant.is_individual else 'организация'
    _send(
        f'[OpenCloud] «{subscription.account_name}» не пополнил баланс ({kind})',
        f'Аккаунт «{subscription.account_name}» ({kind}, {subscription.email}): баланс закончился '
        f'{_date(subscription.paid_until)}. Баланс: {_tiyin(subscription.balance_tiyin)}.',
        list(settings.ORDER_NOTIFY_EMAILS),
        subscription.origin,
    )


# -- Changing the limits ----------------------------------------------------- #

_UNITS = {'vcpu': 'vCPU', 'ram_gb': 'ГБ ОЗУ', 'ssd_gb': 'ГБ SSD', 'hdd_gb': 'ГБ HDD', 'elastic_ip': 'Elastic IP'}


def _limits(limits: dict) -> str:
    return ', '.join(f'{limits[key]} {label}' for key, label in _UNITS.items() if limits.get(key)) or '—'


def limits_changed(subscription, previous: dict) -> None:
    _send(
        f'Лимиты аккаунта «{subscription.account_name}» изменены',
        f'Лимиты аккаунта «{subscription.account_name}» изменены.\n\n'
        f'Было: {_limits(previous)}\nСтало: {_limits(subscription.limits)}\n\n'
        f'Со следующего дня списание идёт по новым лимитам. {_standing(subscription)}\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )
    _send(
        f'[OpenCloud] «{subscription.account_name}» изменил лимиты',
        f'Было: {_limits(previous)}\nСтало: {_limits(subscription.limits)}\n{_standing(subscription)}',
        list(settings.ORDER_NOTIFY_EMAILS),
        subscription.origin,
    )


def payment_reversed(order: Order, subscription) -> None:
    _send(
        f'[OpenCloud] Оплата заказа №{order.pk} отменена в Paylov',
        f'Заказ №{order.pk}, аккаунт «{subscription.account_name}», {_sum(order)}: деньги вернулись клиенту '
        f'и сняты с баланса. {_standing(subscription)}',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


def signup_payment_reversed(order: Order, subscription=None) -> None:
    """The money for a sign-up order came back after an operator approved it."""
    if subscription is not None:
        state = (
            f'Аккаунт «{subscription.account_name}» уже создан и работает: сумма заказа снята с баланса. '
            f'{_standing(subscription)} Физлицо будет приостановлено автоматически, если не оплатит; '
            'организацию приостановите вручную в разделе «Подписки», если нужно.'
        )
    elif order.status == Order.PROVISIONING:
        state = (
            'Аккаунт сейчас создаётся. Когда он будет готов, сумма заказа будет снята с его баланса; '
            'проверьте его в разделе «Подписки».'
        )
    else:
        state = (
            'Аккаунт не создан и создаваться не будет. Если попытка создания уже была, '
            'проверьте, не осталось ли в облаке частично созданного аккаунта.'
        )
    _send(
        f'[OpenCloud] Оплата заказа №{order.pk} отменена в Paylov после одобрения',
        f'Заказ №{order.pk} ({order.account_name}, {order.email}), {_sum(order)}: '
        f'деньги вернулись клиенту.\n\n{state}',
        list(settings.ORDER_NOTIFY_EMAILS),
        order,
    )


# -- Suspension -------------------------------------------------------------- #


def _pay_url() -> str:
    # The e-mail sign-in: a suspended account cannot sign in to the cloud.
    return f'{settings.FRONTEND_BASE_URL.rstrip("/")}/signup'


def account_suspended(subscription) -> None:
    from .suspension import retention_ends

    _send(
        f'Аккаунт «{subscription.account_name}» приостановлен',
        f'Аккаунт «{subscription.account_name}» приостановлен из-за неоплаты. Виртуальные машины '
        'остановлены, вход в облако закрыт. Данные сохранены и хранятся до '
        f'{_date(retention_ends(subscription))}.\n\n'
        f'{_standing(subscription)}\n\n'
        f'Погасить долг можно здесь, войдя по e-mail {subscription.email}: {_pay_url()}\n'
        'После оплаты аккаунт включится, а остановленные машины запустятся сами.\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )
    who = 'автоматически' if subscription.suspended_by == subscription.AUTO else subscription.suspended_by
    _send(
        f'[OpenCloud] «{subscription.account_name}» приостановлен',
        f'Аккаунт «{subscription.account_name}» ({subscription.email}) приостановлен ({who}). '
        f'{subscription.suspend_reason}\nБаланс: {_tiyin(subscription.balance_tiyin)}.',
        list(settings.ORDER_NOTIFY_EMAILS),
        subscription.origin,
    )


def account_resumed(subscription, *, by: str) -> None:
    _send(
        f'Аккаунт «{subscription.account_name}» снова работает',
        f'Аккаунт «{subscription.account_name}» включён: вход в облако открыт, остановленные нами '
        f'виртуальные машины запускаются.\n\n{_standing(subscription)}\n\nOpenCloud',
        [subscription.email],
        subscription.origin,
    )
    who = 'после оплаты' if by == subscription.AUTO else by
    _send(
        f'[OpenCloud] «{subscription.account_name}» возобновлён',
        f'Аккаунт «{subscription.account_name}» возобновлён ({who}). {_standing(subscription)}',
        list(settings.ORDER_NOTIFY_EMAILS),
        subscription.origin,
    )


def retention_over(subscription) -> None:
    _send(
        f'[OpenCloud] «{subscription.account_name}»: срок хранения данных истёк',
        f'Аккаунт «{subscription.account_name}» ({subscription.email}) приостановлен с '
        f'{_date(subscription.suspended_at)}, {settings.SUBSCRIPTION_RETENTION_DAYS} дн. прошли. '
        f'Баланс: {_tiyin(subscription.balance_tiyin)}.\n'
        'Данные не удалены. Решите в админке, что с ними делать.',
        list(settings.ORDER_NOTIFY_EMAILS),
        subscription.origin,
    )
