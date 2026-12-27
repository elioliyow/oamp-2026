"""
Modul rsid_py PALSU yang meniru API 0.25.0 SESUAI keluaran tools/host_inspect.py pada binding pengguna:
  Faceprints: version, features_type (FaceprintsType IntEnum W10|RGB), flags, 3 descriptor[259], reserved[5]
  ExtractedFaceprintsElement: version, features_type (int), flags, features[259]  (scan MENTAH)
  extract_faceprints_for_*(on_result(status, element), on_hint, on_faces[, on_progress]) — semua opsional
  match_faceprints(arg0: element, arg1: Faceprints, arg2: Faceprints) -> MatchResult
Hanya untuk tes — bukan SDK asli.
"""
import enum, types

N, NRES = 259, 5


def feats(face):
    base = ord(face[0]) if face else 0
    return [(base * (i + 1)) % 127 for i in range(N)]


def make(with_host=True, should_update=False, extra_required_param=False, payload="element"):
    m = types.ModuleType("rsid_py")

    class AuthenticateStatus(enum.Enum):
        Success = 0; NoFaceDetected = 1; FaceDetected = 2; LedFlowSuccess = 3; Spoof = 4
        Forbidden = 5; DeviceError = 6; Failure = 7; MaskDetectedInHighSecurity = 8
    class EnrollStatus(enum.Enum):
        Success = 0; NoFaceDetected = 1; FaceDetected = 2; MultipleFacesDetected = 3; Failure = 4
    class FaceprintsType(enum.IntEnum):
        W10 = 0; RGB = 1
    m.AuthenticateStatus, m.EnrollStatus, m.FaceprintsType = AuthenticateStatus, EnrollStatus, FaceprintsType

    def check(k, v, n):
        if len(v) != n:
            raise TypeError(f"Invalid number of elements in setter. Exepceted {n}")

    class Faceprints:
        _SIZES = {"adaptive_descriptor_nomask": N, "adaptive_descriptor_withmask": N,
                  "enroll_descriptor": N, "reserved": NRES}
        def __init__(self):
            object.__setattr__(self, "version", 8)
            object.__setattr__(self, "features_type", FaceprintsType.W10)
            object.__setattr__(self, "flags", 0)
            for k, n in self._SIZES.items():
                object.__setattr__(self, k, [0] * n)
        def __setattr__(self, k, v):
            if k in self._SIZES: check(k, v, self._SIZES[k])
            if k == "features_type" and not isinstance(v, FaceprintsType):
                raise TypeError("features_type harus FaceprintsType")
            object.__setattr__(self, k, v)
    m.Faceprints = Faceprints

    class ExtractedFaceprintsElement:
        def __init__(self):
            object.__setattr__(self, "version", 0)
            object.__setattr__(self, "features_type", 0)
            object.__setattr__(self, "flags", 0)
            object.__setattr__(self, "features", [0] * N)
        def __setattr__(self, k, v):
            if k == "features": check(k, v, N)
            if k == "features_type" and not isinstance(v, int):
                raise TypeError("features_type harus int")
            object.__setattr__(self, k, v)
    m.ExtractedFaceprintsElement = ExtractedFaceprintsElement

    class MatchResult:
        def __init__(self, success, should_update, score):
            self.success, self.should_update, self.score = success, should_update, score
    m.MatchResult = MatchResult

    class FaceAuthenticator:
        users = {}
        face = "A"
        def __init__(self): self.port = None
        def connect(self, port):
            assert isinstance(port, str), "connect() menerima string port"
            self.port = port
        def disconnect(self): self.port = None
        def cancel(self): pass
        # --- Device Mode ---
        def authenticate(self, on_result=None, on_hint=None, on_faces=None):
            on_hint(AuthenticateStatus.FaceDetected)
            for uid, f in self.users.items():
                if f == self.face:
                    return on_result(AuthenticateStatus.Success, uid)
            on_result(AuthenticateStatus.Forbidden, "")
        def enroll(self, on_result=None, on_progress=None, on_hint=None, on_faces=None, *, user_id):
            on_hint(EnrollStatus.FaceDetected); on_progress("p")
            self.users[user_id] = self.face
            on_result(EnrollStatus.Success)
        def remove_user(self, user_id): self.users.pop(user_id, None)
        def query_user_ids(self): return list(self.users)
        # --- Host Mode ---
        def _element(self):
            el = ExtractedFaceprintsElement()
            el.version, el.features_type, el.flags = 8, 1, 3
            el.features = feats(self.face)
            return el
        def _payload(self):
            return self._element() if payload == "element" else Faceprints()      # "wrong" = bentuk tak terduga
        def extract_faceprints_for_auth(self, on_result=None, on_hint=None, on_faces=None):
            on_hint(AuthenticateStatus.FaceDetected)
            if self.face is None: return on_result(AuthenticateStatus.NoFaceDetected, None)
            if self.face == "SPOOF": return on_result(AuthenticateStatus.Spoof, None)
            on_result(AuthenticateStatus.Success, self._payload())
        def extract_faceprints_for_enroll(self, on_result=None, on_progress=None, on_hint=None, on_faces=None):
            on_progress("p")
            on_result(EnrollStatus.Success, self._payload())
        def match_faceprints(self, arg0, arg1, arg2):
            assert isinstance(arg0, ExtractedFaceprintsElement), "arg0 harus ExtractedFaceprintsElement"
            assert isinstance(arg1, Faceprints) and isinstance(arg2, Faceprints), "arg1/arg2 harus Faceprints"
            ok = list(arg0.features) == list(arg1.enroll_descriptor)
            if ok and should_update:
                arg2.version = arg1.version + 1
            return MatchResult(ok, ok and should_update, 0.93 if ok else 0.1)

    FA = FaceAuthenticator
    cb = "collections.abc.Callable"
    faces = f"on_faces: {cb}[[collections.abc.Sequence[rsid_py.FaceRect], typing.SupportsInt], None] = None"
    FA.authenticate.__doc__ = (f"authenticate(self: rsid_py.FaceAuthenticator, on_result: {cb}[[rsid_py.AuthenticateStatus, str], None] = None, "
                               f"on_hint: {cb}[[rsid_py.AuthenticateStatus], None] = None, {faces}) -> None")
    FA.extract_faceprints_for_auth.__doc__ = (
        f"extract_faceprints_for_auth(self: rsid_py.FaceAuthenticator, on_result: {cb}[[rsid_py.AuthenticateStatus, "
        f"rsid_py.ExtractedFaceprintsElement], None] = None, on_hint: {cb}[[rsid_py.AuthenticateStatus], None] = None, {faces}"
        + (", mystery: int" if extra_required_param else "") + ") -> None")
    FA.extract_faceprints_for_enroll.__doc__ = (
        f"extract_faceprints_for_enroll(self: rsid_py.FaceAuthenticator, on_result: {cb}[[rsid_py.EnrollStatus, "
        f"rsid_py.ExtractedFaceprintsElement], None] = None, on_progress: {cb}[[rsid_py.FacePose], None] = None, "
        f"on_hint: {cb}[[rsid_py.EnrollStatus], None] = None, {faces}) -> None")
    FA.match_faceprints.__doc__ = ("match_faceprints(self: rsid_py.FaceAuthenticator, arg0: rsid_py.ExtractedFaceprintsElement, "
                                   "arg1: rsid_py.Faceprints, arg2: rsid_py.Faceprints) -> rsid_py.MatchResult")
    if not with_host:
        del FA.match_faceprints
    m.FaceAuthenticator = FA
    FA.users = {}
    return m
