"""Fast path for the exact user-only Windows DACL produced by icacls."""

import os
import stat


def private_json_children(path):
    """Check the credential files whose inherited ACEs icacls would refresh.

    A same-volume move can leave a file with its old parent's ACL. On an
    unexpected ACL fall back to real directory propagation, never cache the
    directory on the strength of its own DACL alone. Don't follow links or
    descend through unrelated trees (the bridge home can be very large).
    """
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.lower().endswith('.json') and entry.is_file(follow_symlinks=False):
                    if not try_private_acl(entry.path, False, repair_inherited=True):
                        return False
                elif (entry.name.lower().endswith('-accounts') and entry.is_dir(follow_symlinks=False)
                      and not (getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                               & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
                    if not private_json_children(entry.path):
                        return False
        return True
    except OSError:
        return False


def try_private_acl(path, directory, *, repair_inherited=False):
    """Verify a protected directory, or protect a fresh file on every write.

    Never infer permissions from a pathname or from the parent cache. Only
    accept the single full-control ACE for the current process user. The
    initial child sweep can replace stale inherited grants. Fall back to
    icacls for unexpected explicit ACEs, unavailable pywin32 or failed checks.
    """
    try:
        import ntsecuritycon as nt
        import win32api
        import win32security as sec

        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), nt.TOKEN_QUERY)
        try:
            user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        info = sec.DACL_SECURITY_INFORMATION
        sd = sec.GetFileSecurity(str(path), info)
        acl = sd.GetSecurityDescriptorDacl()
        if acl is None or not acl.GetAceCount():
            return False
        if sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED:
            flags = sec.OBJECT_INHERIT_ACE | sec.CONTAINER_INHERIT_ACE if directory else 0
            return (acl.GetAceCount() == 1 and acl.GetAce(0) ==
                    ((sec.ACCESS_ALLOWED_ACE_TYPE, flags), nt.FILE_ALL_ACCESS, user))
        if directory:
            return False
        if repair_inherited:
            # Same-volume moves retain inherited ACEs from the source. Do
            # not erase explicit permissions or deny entries on other files.
            for index in range(acl.GetAceCount()):
                kind, flags = acl.GetAce(index)[0]
                if kind != sec.ACCESS_ALLOWED_ACE_TYPE or not flags & sec.INHERITED_ACE:
                    return False
        elif (acl.GetAceCount() != 1 or acl.GetAce(0) !=
              ((sec.ACCESS_ALLOWED_ACE_TYPE, sec.INHERITED_ACE), nt.FILE_ALL_ACCESS, user)):
            return False
        # An inherited ACE alone is NOT equivalent: the next parent change
        # could expose a credential. Replace it with a protected explicit ACE.
        private = sec.ACL()
        private.AddAccessAllowedAce(sec.ACL_REVISION, nt.FILE_ALL_ACCESS, user)
        sec.SetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                                 info | sec.PROTECTED_DACL_SECURITY_INFORMATION,
                                 None, None, private, None)
        return True
    except Exception:
        return False
