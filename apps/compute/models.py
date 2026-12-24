from django.db import models


class ProjectKey(models.Model):
    """The one key pair a project's Windows machines are made with.

    The cloud encrypts each machine's administrator password with it; the
    cabinet keeps the private half, sealed with the server's vault key, and
    shows the password from it. It is never handed out — one key opens every
    Windows password of the project — and never deleted with a machine.
    """

    project_id = models.CharField(max_length=64, unique=True)
    key_name = models.CharField(max_length=128)
    key_id = models.CharField(max_length=64, blank=True)
    public_key = models.TextField()
    private_key = models.TextField(help_text='Fernet-encrypted PEM.')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.key_name} ({self.project_id})'


class MachineKey(models.Model):
    """A key pair the cabinet added to the cloud for one machine.

    It goes with the machine: deleting the machine deletes the key, unless
    another machine signs in with it. For Windows the private half is kept too,
    encrypted with the server's vault key, so the administrator password can be
    shown again from the cabinet without the client's key file.

    A Windows machine made with its project's key points at that key instead:
    it is shared, so it stays when the machine goes.
    """

    vm_id = models.CharField(max_length=64, unique=True)
    key_name = models.CharField(max_length=128)
    key_id = models.CharField(max_length=64, blank=True)
    private_key = models.TextField(blank=True, help_text='Fernet-encrypted PEM; empty when not kept.')
    project_key = models.ForeignKey(ProjectKey, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='machines')
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def sealed_key(self) -> str:
        """The sealed private key that opens this machine's password, or ''."""
        return self.private_key or (self.project_key.private_key if self.project_key else '')

    def __str__(self):
        return f'{self.key_name} → {self.vm_id}'


class ConsolePassword(models.Model):
    """The password of a Linux machine's user, for its screen (Console).

    Made with a machine that is signed in to by key, so that a client who lost
    the key still gets in. SSH does not take it. The machine is given only its
    hash; if the client changes it inside, this copy stops being the real one.
    """

    vm_id = models.CharField(max_length=64, unique=True)
    login = models.CharField(max_length=64)
    password = models.TextField(help_text='Fernet-encrypted.')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.login} @ {self.vm_id}'
