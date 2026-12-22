import ipaddress
import re

from django.core.exceptions import ValidationError

# Record types whose value must be a hostname. An IP here is always a mistake
# (usually meant to be an A record): BIND reads it as a relative name, e.g.
# `ns1 NS 192.0.2.1` becomes a delegation to "192.0.2.1.<zone>", which only
# warns in named-checkzone and silently breaks resolution.
_HOSTNAME_TYPES = {'NS', 'CNAME', 'PTR', 'MX'}


# CAA: flags (0-255), a tag of letters/digits, then the value.
_CAA_RE = re.compile(r'^(\d{1,3})\s+([A-Za-z0-9]+)\s+(\S.*)$')

# Zone-file text: an escape (\X, or \DDD up to 255), a "quoted" string, and an
# unquoted word. Outside quotes ; starts a comment and ( ) group lines.
_ESCAPE = r'\\(?:[01]\d\d|2[0-4]\d|25[0-5]|\D)'
_QUOTED = rf'"(?:[^"\\]|{_ESCAPE})*"'
_WORD = rf'(?:[^\s"\\;()]|{_ESCAPE})+'
_STRINGS_RE = re.compile(rf'(?:{_QUOTED}|{_WORD}|\s+)+')
_ONE_STRING_RE = re.compile(rf'{_QUOTED}|{_WORD}')


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def validate_record_value(record_type: str, value: str) -> None:
    """Raise ValidationError if `value` can't be valid for `record_type`."""
    value = (value or '').strip()

    # A record is one line of the zone file. A line break inside a value
    # (easy to paste into the textarea, e.g. a DKIM key copied across lines)
    # makes BIND reject the whole zone, so nothing in it publishes any more.
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValidationError(
            'The value must be on one line, with no tabs or line breaks. '
            'For a long TXT value, join it into one line; it is split into '
            '255-character strings automatically.'
        )

    if record_type == 'A':
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            raise ValidationError(f'"{value}" is not a valid IPv4 address.')

    elif record_type == 'AAAA':
        try:
            ipaddress.IPv6Address(value)
        except ValueError:
            raise ValidationError(f'"{value}" is not a valid IPv6 address.')
        if '%' in value:    # Python accepts an interface (fe80::1%eth0), BIND doesn't
            raise ValidationError(
                f'"{value}" names a network interface; leave out the "%" and what follows.')

    elif record_type in _HOSTNAME_TYPES and _is_ip(value.rstrip('.')):
        raise ValidationError(
            f'{record_type} records point to a hostname, not an IP address. '
            f'To give a name an IP, add an A (or AAAA) record instead.'
        )

    elif record_type == 'SOA':
        raise ValidationError(
            'The SOA record is generated from the zone\'s own settings '
            '(Edit Zone), so it can\'t be added as a record.'
        )

    elif record_type == 'SRV':
        parts = value.split()
        if (len(parts) != 3 or not all(p.isdigit() and int(p) <= 65535 for p in parts[:2])):
            raise ValidationError(
                'SRV value must be "weight port target", e.g. "5 5060 sip.example.com." '
                '(the priority goes in the Priority field).'
            )
        if _is_ip(parts[2].rstrip('.')):
            raise ValidationError('The SRV target must be a hostname, not an IP address.')

    elif record_type == 'CAA':
        match = _CAA_RE.match(value)
        if not match or int(match.group(1)) > 255:
            raise ValidationError(
                'CAA value must be "flags tag value", e.g. 0 issue "letsencrypt.org" '
                '(flags 0-255; tag such as issue, issuewild or iodef).'
            )
        if not _ONE_STRING_RE.fullmatch(match.group(3)):
            raise ValidationError(
                'Put the CAA value in one pair of double quotes, e.g. 0 issue "letsencrypt.org" '
                'or 0 issue ";" (without quotes, ";" starts a comment).'
            )

    elif record_type == 'TXT':
        # Written to the zone file as typed when it starts and ends with a
        # quote (zone_engine/generator.py); otherwise quoted and escaped there.
        if value.startswith('"') and value.endswith('"') and not _STRINGS_RE.fullmatch(value):
            raise ValidationError(
                'The quotes in this TXT value don\'t match up. Enter the text without '
                'surrounding quotes (they are added automatically), or write a quote inside '
                'a quoted string as \\" and a backslash as \\\\.'
            )


def validate_priority(record_type: str, priority) -> None:
    """MX and SRV lines need a priority, or the zone file gets "MX None host"."""
    if record_type in ('MX', 'SRV'):
        if priority is None or priority == '':
            raise ValidationError(f'{record_type} records need a priority (e.g. 10).')
        if not 0 <= int(priority) <= 65535:
            raise ValidationError('Priority must be between 0 and 65535.')


# One DNS label: letters, digits, hyphen and underscore (for _dmarc, _sip…),
# not starting or ending with a hyphen.
_LABEL_RE = re.compile(r'^(?!-)[A-Za-z0-9_-]{1,63}(?<!-)$')


def _check_labels(name: str, what: str, allow_wildcard: bool = False) -> None:
    labels = name.split('.')
    if len(name) > 253 or any(not l for l in labels):
        raise ValidationError(f'"{name}" is not a valid {what} (empty label or too long).')
    for i, label in enumerate(labels):
        if allow_wildcard and i == 0 and label == '*':
            continue
        if not _LABEL_RE.match(label):
            raise ValidationError(
                f'"{name}" is not a valid {what}: use letters, digits, "-" and "_" '
                f'separated by dots (no spaces).'
            )


# A host name in BIND's check-names sense: no "_" (unlike other DNS names).
_HOSTNAME_LABEL_RE = re.compile(r'^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$')
# Owners that must be host names, and types whose target must be one. named
# refuses to load a primary zone that breaks this (check-names fail), while
# named-checkzone by default only warns.
_HOSTNAME_OWNER_TYPES = {'A', 'AAAA', 'MX'}
_HOSTNAME_TARGET_TYPES = {'MX', 'NS', 'SRV'}


def _check_hostname(name: str, what: str, allow_wildcard: bool = False) -> None:
    for i, label in enumerate(name.rstrip('.').split('.')):
        if allow_wildcard and i == 0 and label == '*':
            continue
        if not _HOSTNAME_LABEL_RE.match(label):
            raise ValidationError(
                f'"{name}" is not a valid {what}: a host name may only use letters, '
                f'digits and "-" (no "_"), separated by dots.'
            )


# The mailbox part of an SOA contact: no spaces, quotes or zone-file specials.
_MAILBOX_RE = re.compile(r'^[A-Za-z0-9!#$%&\'*+/=?^_`{|}~.-]{1,63}$')


def validate_soa_contact(value: str) -> None:
    """An e-mail address (hostmaster@example.com) or the same written as a DNS
    name (hostmaster.example.com.). Blank is allowed: the zone then uses
    hostmaster.<zone>."""
    value = (value or '').strip()
    if not value:
        return
    if '@' in value:
        mailbox, _, domain = value.rpartition('@')
        if not _MAILBOX_RE.match(mailbox) or mailbox.startswith('.') or mailbox.endswith('.'):
            raise ValidationError(f'"{value}" is not a valid contact address.')
        _check_labels(domain.rstrip('.'), 'contact address domain')
    else:
        _check_labels(value.rstrip('.'), 'SOA contact')


def soa_contact_rname(value: str) -> str:
    """The SOA contact as the zone file writes it: hostmaster@example.com
    becomes hostmaster.example.com. (a dot in the mailbox is escaped, so
    first.last@example.com becomes first\\.last.example.com.)."""
    value = value.strip()
    if '@' in value:
        mailbox, _, domain = value.rpartition('@')
        return f'{mailbox.replace(".", chr(92) + ".")}.{domain.rstrip(".")}.'
    return value.rstrip('.') + '.'


def absolute_name(value: str, zone_name: str) -> str:
    """A hostname target as a full name: "@" is the zone, a name without a
    trailing dot is relative to the zone (as BIND reads it)."""
    value = value.strip()
    zone = zone_name.rstrip('.')
    if value == '@':
        return f'{zone}.'
    return value if value.endswith('.') else f'{value}.{zone}.'


def validate_soa_primary(value: str) -> None:
    """The SOA primary server (MNAME). Blank is allowed: the zone then uses
    its first assigned nameserver."""
    value = (value or '').strip().rstrip('.')
    if value:
        _check_labels(value, 'SOA primary server')
        _check_hostname(value, 'SOA primary server')


def normalize_nameserver_name(name: str) -> str:
    """Drop a trailing dot and check it's a host name. It becomes an NS record
    in every zone the server is assigned to, so a bad one stops them all."""
    name = (name or '').strip()
    name = name[:-1] if name.endswith('.') else name
    _check_labels(name, 'nameserver name')
    _check_hostname(name, 'nameserver name')
    return name


def normalize_zone_name(name: str) -> str:
    """Lower-case, drop a trailing dot, and check it's a valid domain name."""
    name = (name or '').strip().lower().rstrip('.')
    if not name:
        raise ValidationError('Enter the zone name, e.g. example.com.')
    _check_labels(name, 'zone name')
    return name


def normalize_owner(name: str, zone_name: str, record_type: str = None) -> str:
    """Return the record name relative to the zone ('@' for the apex), or raise.

    A name without a trailing dot is relative to the zone in a zone file, so
    "www.example.com" typed as a name in example.com would become
    "www.example.com.example.com.". Names that end with the zone's own name
    (with or without the dot) are made relative; names ending with a dot must
    be inside the zone.
    """
    raw = (name or '').strip()
    zone = zone_name.lower().rstrip('.')
    if raw in ('', '@'):
        return '@'
    low = raw.lower()
    if low.rstrip('.') == zone:
        return '@'
    for suffix in (f'.{zone}.', f'.{zone}'):
        if low.endswith(suffix):
            raw = raw[:-len(suffix)]
            break
    else:
        if raw.endswith('.'):
            raise ValidationError(
                f'"{raw}" is outside this zone ({zone}). Enter a name in the zone, '
                f'e.g. "www" or "www.{zone}".'
            )
    _check_labels(raw, 'record name', allow_wildcard=True)
    if record_type in _HOSTNAME_OWNER_TYPES:
        _check_hostname(raw, f'name for an {record_type} record', allow_wildcard=True)
    if len(raw) + 1 + len(zone) > 253:
        raise ValidationError(
            f'"{raw}.{zone}" is too long: a full DNS name can have at most 253 characters.')
    return raw


# Types whose value (or, for SRV, last field) is a hostname BIND will make
# relative to $ORIGIN unless it ends with a dot.
_TARGET_TYPES = {'CNAME', 'NS', 'PTR', 'MX', 'SRV'}


def normalize_target(record_type: str, value: str, zone_name: str) -> str:
    """Return `value` with an unambiguous hostname target, or raise.

    In a zone file a name without a trailing dot is relative, so a CNAME to
    "www.example.com" in zone example.com is read as
    "www.example.com.example.com." — a name that doesn't exist, and that
    named-checkzone doesn't flag. Rules for the target:

    - ends with a dot, "@", or a single label ("www"): left as is;
    - ends with the zone's own name ("www.example.com"): the missing dot is
      added, since that's the only thing it can mean;
    - any other dotted name ("www.other.org", "mail.eu"): rejected, because
      it could be an outside host missing its dot or a longer relative name,
      and guessing wrong silently breaks resolution.
    """
    if record_type not in _TARGET_TYPES:
        return value
    value = (value or '').strip()
    if not value:
        return value
    head, sep, target = value.rpartition(' ') if record_type == 'SRV' else ('', '', value)
    if target == '.' and record_type in ('MX', 'SRV'):
        return value    # "no mail" (RFC 7505) / "no such service" (RFC 2782)
    if target != '@':
        if record_type in _HOSTNAME_TARGET_TYPES:
            _check_hostname(target, f'{record_type} target')
        else:
            _check_labels(target.rstrip('.'), f'{record_type} target')
    if target.endswith('.') or target == '@' or '.' not in target:
        return value

    zone = zone_name.lower().rstrip('.')
    if target.lower() == zone or target.lower().endswith('.' + zone):
        return f'{head}{sep}{target}.'

    relative = f'{target}.{zone}.'
    raise ValidationError(
        f'"{target}" has no trailing dot, so DNS would read it as '
        f'"{relative}". For a host outside this zone, end it with a dot: '
        f'"{target}.". If you really mean "{relative}", enter that in full, '
        f'including the final dot.'
    )


def _owner(name: str, zone_name: str) -> str:
    """Normalise a record name to its zone-relative owner ('@' for the apex)."""
    name = (name or '').strip().lower()
    zone = zone_name.lower().rstrip('.')
    if name in ('', '@', f'{zone}.'):
        return '@'
    if name.endswith(f'.{zone}.'):
        return name[:-len(zone) - 2]
    return name


def _same_value(record_type: str, a: str, b: str) -> bool:
    a, b = (a or '').strip(), (b or '').strip()
    if record_type in ('A', 'AAAA'):
        try:
            return ipaddress.ip_address(a) == ipaddress.ip_address(b)
        except ValueError:
            pass
    if record_type in ('TXT', 'CAA'):
        return a == b
    return a.lower() == b.lower()


def _in_zone_target(record_type, value, zone_name):
    """The zone-relative owner a hostname target points to ('@' for the
    apex), or None if it isn't a hostname type or is outside the zone."""
    if record_type not in _TARGET_TYPES:
        return None
    target = (value or '').strip().split()[-1:] or ['']
    target = target[0].lower()
    zone = zone_name.lower().rstrip('.')
    if target in ('@', f'{zone}.'):
        return '@'
    if target.endswith(f'.{zone}.'):
        return target[:-len(zone) - 2]
    if target.endswith('.') or not target:
        return None
    return target   # relative to the zone


def validate_record_conflicts(zone, record_type, name, value,
                              priority=None, exclude_pk=None) -> None:
    """
    Reject a record that named-checkzone would fail, or that repeats one
    already in the zone. Only active records are compared, since inactive
    ones aren't written to the zone file.

    Raises ValidationError keyed by field ('name' or 'value').
    """
    from django.db.models import Q

    owner = _owner(name, zone.name)
    label = '@ (the zone apex)' if owner == '@' else f'"{owner}"'

    if record_type == 'CNAME' and owner == '@':
        raise ValidationError({'name': (
            'The zone apex (@) can\'t have a CNAME, because it always has SOA '
            'and NS records. Use A/AAAA records for the apex instead.'
        )})

    if owner == '@':
        variants = ['@', '', f'{zone.name.rstrip(".")}.']
    else:
        variants = [owner, f'{owner}.{zone.name.rstrip(".")}.']
    same_name = Q()
    for v in variants:
        same_name |= Q(name__iexact=v)

    others = zone.records.filter(same_name, is_active=True)
    if exclude_pk:
        others = others.exclude(pk=exclude_pk)

    for rec in others.filter(record_type=record_type):
        if (_same_value(record_type, rec.value, value)
                and (record_type not in ('MX', 'SRV') or rec.priority == priority)):
            raise ValidationError({'value': (
                f'{label} already has this {record_type} record. '
                f'To add another, use a different value.'
            )})

    if record_type == 'MX':
        other_mx = others.filter(record_type='MX')
        if (value or '').strip() == '.':
            clash = other_mx.exists()
        else:
            clash = other_mx.filter(value='.').exists()
        if clash:
            raise ValidationError({'value': (
                f'An MX record to "." says {label} accepts no mail, so it must be the '
                f'only MX record there. Delete the other MX record first.'
            )})

    target = _in_zone_target(record_type, value, zone.name)
    if record_type == 'CNAME' and target == owner:
        raise ValidationError({'value': (
            f'A CNAME can\'t point to its own name ({label}): lookups would loop.'
        )})
    if record_type in ('MX', 'SRV', 'NS') and target is not None:
        target_q = Q(name__iexact=target)
        if target == '@':
            target_q |= Q(name='') | Q(name__iexact=f'{zone.name.rstrip(".")}.')
        if zone.records.filter(target_q, record_type='CNAME', is_active=True).exists():
            raise ValidationError({'value': (
                f'"{target}" is a CNAME, and an {record_type} record must point to a '
                f'name with its own A/AAAA records (RFC 2181). Point it at the '
                f'CNAME\'s target instead.'
            )})

    if record_type == 'CNAME':
        existing = others.first()
        if existing:
            raise ValidationError({'name': (
                f'{label} already has a {existing.record_type} record. A name '
                f'with a CNAME can\'t have any other records (including '
                f'another CNAME) — delete or rename the other record first.'
            )})
    else:
        cname = others.filter(record_type='CNAME').first()
        if cname:
            raise ValidationError({'name': (
                f'{label} is a CNAME (to {cname.value}), so it can\'t have '
                f'other records. Delete the CNAME first, or use another name.'
            )})
