//! Windows process isolation primitive. All unsafe platform calls live in this crate.
//! A successful launch always uses an LPAC token and a single-process job.
#![cfg(windows)]
#![deny(unsafe_op_in_unsafe_fn)]
mod runtime;
pub use runtime::{Runtime, run_script};

use std::{
    ffi::{OsStr, OsString},
    fs::{self, File, OpenOptions},
    io,
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::{Path, PathBuf},
    ptr::{null, null_mut},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::*,
    Security::{Authorization::*, Isolation::*, *},
    Storage::FileSystem::CreateDirectoryW,
    System::{
        JobObjects::*,
        Pipes::CreatePipe,
        SystemInformation::GetWindowsDirectoryW,
        Threading::*,
        WindowsProgramming::{
            PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT,
            PROCESS_CREATION_CHILD_PROCESS_RESTRICTED,
        },
    },
};

const MAX_IMAGE: u64 = 512 * 1024 * 1024;

fn win_error(op: &str) -> String {
    let code = io::Error::last_os_error().raw_os_error().unwrap_or(-1);
    format!("Sandbox: {op} failed (Windows {code})")
}

fn check(ok: i32, op: &str) -> Result<(), String> {
    if ok == 0 { Err(win_error(op)) } else { Ok(()) }
}

fn wide(s: impl AsRef<OsStr>) -> Vec<u16> {
    s.as_ref().encode_wide().chain(Some(0)).collect()
}

// Allocation returned by ConvertSidToStringSidW or the SDDL converter.
struct Local(*mut std::ffi::c_void);
impl Drop for Local {
    fn drop(&mut self) {
        // SAFETY: this allocation is owned by this wrapper and released once.
        unsafe {
            LocalFree(self.0);
        }
    }
}

struct Profile {
    name: Vec<u16>,
    sid: PSID,
    active: bool,
}
impl Profile {
    fn new() -> Result<Self, String> {
        let name = wide(format!("Jig.Agent.{}", uuid::Uuid::new_v4().simple()));
        let mut sid = null_mut();
        // SAFETY: NUL-terminated strings outlive the call. No capabilities are requested.
        let hr = unsafe {
            CreateAppContainerProfile(
                name.as_ptr(),
                name.as_ptr(),
                name.as_ptr(),
                null(),
                0,
                &mut sid,
            )
        };
        if hr < 0 {
            return Err(format!(
                "Sandbox: isolated profile creation failed ({hr:#x})"
            ));
        }
        Ok(Self {
            name,
            sid,
            active: true,
        })
    }
    fn remove(&mut self) -> Result<(), String> {
        if self.active {
            for _ in 0..4 {
                // SAFETY: this name was exclusively created for this specific run.
                if unsafe { DeleteAppContainerProfile(self.name.as_ptr()) } >= 0 {
                    self.active = false;
                    return Ok(());
                }
                thread::sleep(Duration::from_millis(50));
            }
            return Err("Sandbox: could not remove the temporary profile".into());
        }
        Ok(())
    }
    fn sid_string(&self) -> Result<String, String> {
        let mut text = null_mut();
        // SAFETY: the OS returns a NUL-terminated string for a live AppContainer SID.
        unsafe {
            check(
                ConvertSidToStringSidW(self.sid, &mut text),
                "convert package SID",
            )?;
            let _text = Local(text.cast());
            let mut len = 0;
            while *text.add(len) != 0 {
                len += 1;
            }
            Ok(String::from_utf16_lossy(std::slice::from_raw_parts(
                text, len,
            )))
        }
    }
}
impl Drop for Profile {
    fn drop(&mut self) {
        let _ = self.remove();
        // SAFETY: profile creation returns an owned SID allocated with the SID allocator.
        unsafe {
            FreeSid(self.sid);
        }
    }
}

/// Never edit the ACL on the user's executable, workspace or profile tree.
struct Stage {
    path: PathBuf,
    cwd: PathBuf,
    interpreter: bool,
    active: bool,
}
impl Stage {
    fn new(profile: &Profile) -> Result<Self, String> {
        let path =
            std::env::temp_dir().join(format!("jig-image-{}", uuid::Uuid::new_v4().simple()));
        let sddl = wide(format!(
            "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)(A;OICI;FRFX;;;{})",
            profile.sid_string()?
        ));
        let mut desc = null_mut();
        // SAFETY: create a new directory with a protected DACL in one operation.
        // The descriptor and all strings are valid for the entire call.
        unsafe {
            check(
                ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    sddl.as_ptr(),
                    SDDL_REVISION_1,
                    &mut desc,
                    null_mut(),
                ),
                "build private image ACL",
            )?;
            let _desc = Local(desc);
            let attrs = SECURITY_ATTRIBUTES {
                nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
                lpSecurityDescriptor: desc,
                bInheritHandle: 0,
            };
            check(
                CreateDirectoryW(wide(&path).as_ptr(), &attrs),
                "create private image directory",
            )?;
        }
        Ok(Self {
            cwd: path.clone(),
            interpreter: false,
            path,
            active: true,
        })
    }
    fn image(&self) -> PathBuf {
        self.path.join("agent.exe")
    }
    fn stage(&self, source: File) -> Result<(), String> {
        // Copy only the unnamed data stream into a new ACL-inheriting file.
        let mut dest = File::create_new(self.image())
            .map_err(|_| "Sandbox: cannot create isolated executable")?;
        let metadata = source
            .metadata()
            .map_err(|_| "Sandbox: cannot inspect executable")?;
        if !metadata.is_file() || metadata.len() > MAX_IMAGE {
            return Err("Sandbox: invalid executable".into());
        }
        let bytes = io::copy(&mut std::io::Read::take(source, MAX_IMAGE + 1), &mut dest)
            .map_err(|_| "Sandbox: cannot stage executable")?;
        if bytes != metadata.len() || bytes > MAX_IMAGE {
            return Err("Sandbox: executable size changed while staging".into());
        }
        Ok(())
    }
    fn remove(&mut self) -> Result<(), String> {
        if !self.active {
            return Ok(());
        }
        // Only this newly created, protected directory belongs to the run.
        // Resolve it again after the job has stopped. Never follow a replaced root.
        use std::os::windows::fs::MetadataExt;
        let dir = self
            .path
            .canonicalize()
            .map_err(|_| "Sandbox: missing staging area")?;
        let parent = std::env::temp_dir()
            .canonicalize()
            .map_err(|_| "Sandbox: missing temp root")?;
        let basename = self.path.file_name().ok_or("Sandbox: invalid image root")?;
        let meta = self
            .path
            .symlink_metadata()
            .map_err(|_| "Sandbox: missing image metadata")?;
        if !dir.is_absolute()
            || dir != parent.join(basename)
            || !basename.to_string_lossy().starts_with("jig-image-")
            || !meta.is_dir()
            || meta.file_attributes() & 0x400 != 0
        {
            return Err("Sandbox: staging root changed".into());
        }
        fs::remove_dir_all(dir).map_err(|_| "Sandbox: cannot remove private image")?;
        self.active = false;
        Ok(())
    }
}
impl Drop for Stage {
    fn drop(&mut self) {
        let _ = self.remove();
    }
}

fn pipe() -> Result<(File, File), String> {
    let (mut read, mut write) = (null_mut(), null_mut());
    // SAFETY: CreatePipe returns two new, owned handles. Neither is initially inheritable.
    unsafe {
        check(
            CreatePipe(&mut read, &mut write, null(), 0),
            "create private IPC",
        )?;
        Ok((File::from_raw_handle(read), File::from_raw_handle(write)))
    }
}

fn job() -> Result<OwnedHandle, String> {
    // SAFETY: the job has no name or inherited handle. Information structs use
    // the corresponding Win32 layout and remain live until SetInformation returns.
    unsafe {
        let raw = CreateJobObjectW(null(), null());
        if raw.is_null() {
            return Err(win_error("create job"));
        }
        let job = OwnedHandle::from_raw_handle(raw);
        let limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
            BasicLimitInformation: JOBOBJECT_BASIC_LIMIT_INFORMATION {
                LimitFlags: JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                    | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    | JOB_OBJECT_LIMIT_PROCESS_MEMORY,
                ActiveProcessLimit: 1,
                ..Default::default()
            },
            ProcessMemoryLimit: 512 * 1024 * 1024,
            ..Default::default()
        };
        check(
            SetInformationJobObject(
                raw,
                JobObjectExtendedLimitInformation,
                (&raw const limits).cast(),
                size_of_val(&limits) as u32,
            ),
            "limit job",
        )?;
        let ui = JOBOBJECT_BASIC_UI_RESTRICTIONS {
            UIRestrictionsClass: JOB_OBJECT_UILIMIT_HANDLES
                | JOB_OBJECT_UILIMIT_READCLIPBOARD
                | JOB_OBJECT_UILIMIT_WRITECLIPBOARD
                | JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS
                | JOB_OBJECT_UILIMIT_DISPLAYSETTINGS
                | JOB_OBJECT_UILIMIT_GLOBALATOMS
                | JOB_OBJECT_UILIMIT_DESKTOP
                | JOB_OBJECT_UILIMIT_EXITWINDOWS,
        };
        check(
            SetInformationJobObject(
                raw,
                JobObjectBasicUIRestrictions,
                (&raw const ui).cast(),
                size_of_val(&ui) as u32,
            ),
            "restrict desktop interactions",
        )?;
        Ok(job)
    }
}

// The list contains borrowed pointers. Its lifetime must end before the attribute values.
struct Attributes<'a> {
    storage: Vec<usize>,
    _values: std::marker::PhantomData<&'a ()>,
}
impl<'a> Attributes<'a> {
    fn new(count: u32) -> Result<Self, String> {
        let mut bytes = 0;
        // SAFETY: the first call queries the required size, the second uses
        // a pointer-aligned allocation of at least that many bytes.
        unsafe {
            InitializeProcThreadAttributeList(null_mut(), count, 0, &mut bytes);
            if bytes == 0 || bytes > 65536 {
                return Err(win_error("size process attributes"));
            }
            let mut a = Self {
                storage: vec![0; bytes.div_ceil(size_of::<usize>())],
                _values: std::marker::PhantomData,
            };
            if InitializeProcThreadAttributeList(a.ptr(), count, 0, &mut bytes) == 0 {
                let err = win_error("initialize process attributes");
                a.storage.clear();
                return Err(err);
            }
            Ok(a)
        }
    }
    fn ptr(&mut self) -> LPPROC_THREAD_ATTRIBUTE_LIST {
        self.storage.as_mut_ptr().cast()
    }
    fn add<T>(&mut self, key: u32, value: &'a T) -> Result<(), String> {
        // SAFETY: this private helper is used only for the matching Win32 type
        // at each call site below. No storage is resized after initialization.
        unsafe {
            check(
                UpdateProcThreadAttribute(
                    self.ptr(),
                    0,
                    key as usize,
                    (value as *const T).cast(),
                    size_of::<T>(),
                    null_mut(),
                    null(),
                ),
                "set mandatory process attribute",
            )
        }
    }
}
impl Drop for Attributes<'_> {
    fn drop(&mut self) {
        if !self.storage.is_empty() {
            // SAFETY: storage is still allocated and the list was initialized once.
            unsafe {
                DeleteProcThreadAttributeList(self.ptr());
            }
        }
    }
}

fn command_line(image: &Path, args: &[&str]) -> Result<Vec<u16>, String> {
    let mut cmd = OsString::from("\"");
    cmd.push(image);
    cmd.push("\"");
    for arg in args {
        if arg.contains('\0') {
            return Err("Sandbox: invalid argument".into());
        }
        // In quotes, double backslashes before a quote and before the closing delimiter.
        let mut token = String::from(" \"");
        let mut slashes = 0;
        for ch in arg.chars() {
            if ch == '\\' {
                slashes += 1;
                continue;
            }
            token.extend(std::iter::repeat_n(
                '\\',
                if ch == '"' { 2 * slashes + 1 } else { slashes },
            ));
            token.push(ch);
            slashes = 0;
        }
        token.extend(std::iter::repeat_n('\\', 2 * slashes));
        token.push('"');
        cmd.push(token);
    }
    let data = wide(cmd);
    if data.len() > 32767 {
        return Err("Sandbox: command line too long".into());
    }
    Ok(data)
}

fn environment(profile: &Profile) -> Result<Vec<u16>, String> {
    let mut root = [0u16; 32768];
    // SAFETY: root is writable for the stated number of Unicode characters.
    let len = unsafe { GetWindowsDirectoryW(root.as_mut_ptr(), root.len() as u32) } as usize;
    if len == 0 || len >= root.len() {
        return Err(win_error("find Windows directory"));
    }
    let windows = OsString::from_wide(&root[..len]);
    let sid = wide(profile.sid_string()?);
    let mut ptr = null_mut();
    // SAFETY: this API provides a NUL-terminated path owned by the COM allocator.
    let folder = unsafe {
        let hr = GetAppContainerFolderPath(sid.as_ptr(), &mut ptr);
        if hr < 0 || ptr.is_null() {
            return Err(format!(
                "Sandbox: cannot get private profile folder ({hr:#x})"
            ));
        }
        let mut len = 0;
        while *ptr.add(len) != 0 {
            len += 1;
        }
        let path = OsString::from_wide(std::slice::from_raw_parts(ptr, len));
        windows_sys::Win32::System::Com::CoTaskMemFree(ptr.cast());
        path
    };
    let temp = Path::new(&folder).join("Temp").into_os_string();
    let mut env = vec![];
    // AppContainer process creation requires a profile and temporary paths.
    // None of the ambient application's credentials or search paths are copied.
    for (key, value) in [
        ("APPDATA=", &folder),
        ("LOCALAPPDATA=", &folder),
        ("SystemRoot=", &windows),
        ("TEMP=", &temp),
        ("TMP=", &temp),
        ("USERPROFILE=", &folder),
        ("windir=", &windows),
    ] {
        let mut pair = OsString::from(key);
        pair.push(value);
        env.extend(wide(pair));
    }
    env.push(0);
    Ok(env)
}

// Check the actual access decision. TokenIsLessPrivilegedAppContainer is not
// queryable on every LPAC-capable Windows build. Use two in-memory descriptors:
// an explicit grant to this package must work, an all-app-packages grant must not.
fn check_lpac(token: &OwnedHandle, profile: &Profile) -> Result<(), String> {
    let mut copy = null_mut();
    // SAFETY: DuplicateToken returns an owned impersonation token for AccessCheck.
    // It is never installed on the host or a thread.
    unsafe {
        check(
            DuplicateToken(token.as_raw_handle(), SecurityIdentification, &mut copy),
            "duplicate token for access check",
        )?;
        let _owned = OwnedHandle::from_raw_handle(copy);
        for (sid, expected) in [
            (profile.sid_string()?, true),
            ("S-1-15-2-1".to_owned(), false),
        ] {
            let text = wide(format!("O:SYG:SYD:P(A;;0x1;;;WD)(A;;0x1;;;{sid})"));
            let mut descriptor = null_mut();
            check(
                ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    text.as_ptr(),
                    SDDL_REVISION_1,
                    &mut descriptor,
                    null_mut(),
                ),
                "construct access check",
            )?;
            let _desc = Local(descriptor);
            let mapping = GENERIC_MAPPING {
                GenericRead: 1,
                GenericWrite: 2,
                GenericExecute: 4,
                GenericAll: 7,
            };
            let mut privileges = [0usize; 64];
            let mut size = size_of_val(&privileges) as u32;
            let mut granted = 0;
            let mut status = 0;
            check(
                AccessCheck(
                    descriptor,
                    copy,
                    1,
                    &mapping,
                    privileges.as_mut_ptr().cast(),
                    &mut size,
                    &mut granted,
                    &mut status,
                ),
                "verify restricted access",
            )?;
            if (status != 0 && granted & 1 == 1) != expected {
                return Err(if expected {
                    "Sandbox: explicit package access missing"
                } else {
                    "Sandbox: broad app-package grant still effective"
                }
                .into());
            }
        }
    }
    Ok(())
}

// DeriveCapabilitySidsFromName("registryRead") on Windows. This is the only
// extra SID allowed for interpreter bootstrap, including Winsock initialization.
// Network capabilities are deliberately absent. Native EXEs retain zero capabilities.
const REGISTRY_READ: &str = "S-1-15-3-1024-1065365936-1281604716-3511738428-1654721687-432734479-3232135806-4053264122-3456934681";
const GROUP_ENABLED: u32 = 4;

struct Process {
    process: OwnedHandle,
    thread: OwnedHandle,
    _job: OwnedHandle,
}
impl Process {
    fn handle(&self) -> HANDLE {
        self.process.as_raw_handle()
    }

    fn verify(&self, profile: &Profile, expected: Option<&Local>) -> Result<(), String> {
        let mut token = null_mut();
        // SAFETY: Process and job handles are held until after verification.
        // Token variable-length records are kept in aligned storage for their entire use.
        unsafe {
            let mut member = 0;
            check(
                IsProcessInJob(self.handle(), self._job.as_raw_handle(), &mut member),
                "verify job membership",
            )?;
            if member == 0 {
                return Err("Sandbox: job not enforced".into());
            }
            check(
                OpenProcessToken(self.handle(), TOKEN_QUERY | TOKEN_DUPLICATE, &mut token),
                "open suspended process token",
            )?;
            let _token = OwnedHandle::from_raw_handle(token);
            let mut len = 0;
            let mut result = 0u32;
            check(
                GetTokenInformation(
                    token,
                    TokenIsAppContainer,
                    (&raw mut result).cast(),
                    4,
                    &mut len,
                ),
                "verify AppContainer token",
            )?;
            if result != 1 || len != 4 {
                return Err("Sandbox: AppContainer token missing".into());
            }
            check_lpac(&_token, profile)?;
            let mut data = [0usize; 128];
            check(
                GetTokenInformation(
                    token,
                    TokenAppContainerSid,
                    data.as_mut_ptr().cast(),
                    size_of_val(&data) as u32,
                    &mut len,
                ),
                "verify package",
            )?;
            let package = &*data.as_ptr().cast::<TOKEN_APPCONTAINER_INFORMATION>();
            if package.TokenAppContainer.is_null()
                || EqualSid(package.TokenAppContainer, profile.sid) == 0
            {
                return Err("Sandbox: unexpected package SID".into());
            }
            check(
                GetTokenInformation(
                    token,
                    TokenCapabilities,
                    data.as_mut_ptr().cast(),
                    size_of_val(&data) as u32,
                    &mut len,
                ),
                "verify capabilities",
            )?;
            // TOKEN_GROUPS starts with a DWORD count even if there are zero entries.
            if len < 4 || *data.as_ptr().cast::<u32>() != u32::from(expected.is_some()) {
                return Err("Sandbox: unexpected capabilities".into());
            }
            if let Some(sid) = expected {
                if (len as usize) < size_of::<TOKEN_GROUPS>() {
                    return Err("Sandbox: truncated capabilities".into());
                }
                let entry = (*data.as_ptr().cast::<TOKEN_GROUPS>()).Groups[0];
                if EqualSid(entry.Sid, sid.0) == 0 || entry.Attributes & GROUP_ENABLED == 0 {
                    return Err("Sandbox: unexpected script capability".into());
                }
            }
        }
        Ok(())
    }
    fn stop(&self) -> bool {
        // SAFETY: own both the process and its non-breakaway job. Also covers a
        // suspended child that fails token validation before its first instruction.
        unsafe {
            if WaitForSingleObject(self.handle(), 0) != WAIT_OBJECT_0 {
                TerminateJobObject(self._job.as_raw_handle(), 1);
                TerminateProcess(self.handle(), 1);
                return WaitForSingleObject(self.handle(), 1500) == WAIT_OBJECT_0;
            }
            true
        }
    }
}
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.stop();
    }
}

fn spawn(stage: &Stage, profile: &Profile, args: &[&str]) -> Result<(Process, File, File), String> {
    let image = stage.image();
    let mut cmd = command_line(&image, args)?;
    let env = environment(profile)?;
    let (stdin, reply) = pipe()?;
    let (requests, stdout) = pipe()?;
    let stderr = OpenOptions::new()
        .write(true)
        .open("NUL")
        .map_err(|_| "Sandbox: cannot isolate stderr")?;
    let handles = [
        stdin.as_raw_handle(),
        stdout.as_raw_handle(),
        stderr.as_raw_handle(),
    ];
    let job = job()?;
    let jobs = [job.as_raw_handle()];
    let bootstrap = if stage.interpreter {
        let mut sid = null_mut();
        // SAFETY: convert the fixed system capability SID. The owned allocation
        // stays live through process creation and verification of the actual token.
        unsafe {
            check(
                ConvertStringSidToSidW(wide(REGISTRY_READ).as_ptr(), &mut sid),
                "resolve registryRead capability",
            )?;
        }
        Some(Local(sid))
    } else {
        None
    };
    let mut entry = SID_AND_ATTRIBUTES::default();
    let mut capabilities = SECURITY_CAPABILITIES {
        AppContainerSid: profile.sid,
        ..Default::default()
    };
    if let Some(sid) = &bootstrap {
        entry.Sid = sid.0;
        entry.Attributes = GROUP_ENABLED;
        capabilities.Capabilities = &mut entry;
        capabilities.CapabilityCount = 1;
    }
    let lpac = PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT;
    let no_children = PROCESS_CREATION_CHILD_PROCESS_RESTRICTED;
    let mut attrs = Attributes::new(5)?;
    attrs.add(PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, &capabilities)?;
    attrs.add(PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY, &lpac)?;
    attrs.add(PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY, &no_children)?;
    attrs.add(PROC_THREAD_ATTRIBUTE_JOB_LIST, &jobs)?;
    attrs.add(PROC_THREAD_ATTRIBUTE_HANDLE_LIST, &handles)?;
    let start = STARTUPINFOEXW {
        StartupInfo: STARTUPINFOW {
            cb: size_of::<STARTUPINFOEXW>() as u32,
            dwFlags: STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW,
            wShowWindow: 0,
            hStdInput: handles[0],
            hStdOutput: handles[1],
            hStdError: handles[2],
            ..Default::default()
        },
        lpAttributeList: attrs.ptr(),
    };
    let mut info = PROCESS_INFORMATION::default();
    // A private console would initialize a console host inside the one-process
    // job. A detached console application needs only the explicit pipe handles.
    let creation_flags = DETACHED_PROCESS
        | CREATE_SUSPENDED
        | EXTENDED_STARTUPINFO_PRESENT
        | CREATE_UNICODE_ENVIRONMENT
        | BELOW_NORMAL_PRIORITY_CLASS;
    // SAFETY: every attribute, pipe and UTF-16 argument survives CreateProcessW.
    // Only these three child handles appear in the explicit handle allowlist.
    let child = unsafe {
        for h in handles {
            check(
                SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT),
                "select child handles",
            )?;
        }
        check(
            CreateProcessW(
                wide(&image).as_ptr(),
                cmd.as_mut_ptr(),
                null(),
                null(),
                1,
                creation_flags,
                env.as_ptr().cast(),
                wide(&stage.cwd).as_ptr(),
                &start.StartupInfo,
                &mut info,
            ),
            "create suspended LPAC process",
        )?;
        Process {
            process: OwnedHandle::from_raw_handle(info.hProcess),
            thread: OwnedHandle::from_raw_handle(info.hThread),
            _job: job,
        }
    };
    drop(attrs);
    drop((stdin, stdout, stderr));
    child.verify(profile, bootstrap.as_ref())?;
    Ok((child, requests, reply))
}

fn supervise<F>(
    stage: &Stage,
    profile: &Profile,
    args: &[&str],
    timeout: u64,
    broker: F,
) -> Result<(u32, usize), String>
where
    F: FnOnce(File, File, Arc<AtomicBool>) -> Result<usize, String> + Send + 'static,
{
    let (child, requests, reply) = spawn(stage, profile, args)?;
    let stop = Arc::new(AtomicBool::new(false));
    let signal = stop.clone();
    let worker = thread::Builder::new()
        .name("jig-broker".into())
        .spawn(move || broker(requests, reply, signal))
        .map_err(|_| "Sandbox: cannot start broker")?;
    let started = Instant::now();
    let run = || -> Result<u32, String> {
        // SAFETY: only a verified, suspended process can reach this point.
        if unsafe { ResumeThread(child.thread.as_raw_handle()) } != 1 {
            return Err(win_error("resume verified process"));
        }
        loop {
            // SAFETY: the child handle is live throughout the wait and exit-code query.
            let status = unsafe { WaitForSingleObject(child.handle(), 20) };
            if status == WAIT_OBJECT_0 {
                let mut exit = 0;
                check(
                    unsafe { GetExitCodeProcess(child.handle(), &mut exit) },
                    "read agent exit code",
                )?;
                return Ok(exit);
            }
            if status != WAIT_TIMEOUT {
                return Err(win_error("wait for agent"));
            }
            if started.elapsed() >= Duration::from_secs(timeout) {
                return Err("Sandbox timeout: agent terminated".into());
            }
        }
    };
    let exit = run();
    if exit.is_err() {
        stop.store(true, Ordering::Release);
        if !child.stop() {
            return Err("Sandbox: process termination could not be confirmed".into());
        }
    }
    // Release the kill-on-close job before waiting for the broker. A foreign
    // handle or a stalled local filesystem must not block the caller forever.
    drop(child);
    let deadline = Instant::now() + Duration::from_secs(2);
    while !worker.is_finished() {
        if Instant::now() >= deadline {
            stop.store(true, Ordering::Release);
            return Err("Sandbox: broker shutdown timed out".into());
        }
        thread::sleep(Duration::from_millis(5));
    }
    let count = worker.join().map_err(|_| "Sandbox: broker failed")?;
    Ok((exit?, count?))
}

/// Launch a newly staged executable. The caller owns the broker, never the child.
/// This function deliberately has no path for unsandboxed execution.
pub fn run<F>(exe: &Path, args: &[&str], timeout: u64, broker: F) -> Result<(u32, usize), String>
where
    F: FnOnce(File, File, Arc<AtomicBool>) -> Result<usize, String> + Send + 'static,
{
    use std::os::windows::fs::MetadataExt;
    use std::path::{Component, Prefix};
    let local = matches!(exe.components().next(), Some(Component::Prefix(p)) if matches!(p.kind(),Prefix::Disk(_)|Prefix::VerbatimDisk(_)));
    if !local
        || !exe.is_absolute()
        || !exe
            .extension()
            .is_some_and(|s| s.eq_ignore_ascii_case("exe"))
        || !(1..=600).contains(&timeout)
    {
        return Err("Sandbox: expected a local absolute .exe and bounded timeout".into());
    }
    let metadata = exe
        .symlink_metadata()
        .map_err(|_| "Sandbox: cannot inspect agent executable")?;
    if !metadata.is_file() || metadata.file_attributes() & 0x400 != 0 || metadata.len() > MAX_IMAGE
    {
        return Err("Sandbox: require an ordinary executable up to 512 MiB".into());
    }
    let source = File::open(exe).map_err(|_| "Sandbox: cannot read agent executable")?;
    let mut profile = Profile::new()?;
    let mut stage = Stage::new(&profile)?;
    stage.stage(source)?;
    let result = supervise(&stage, &profile, args, timeout, broker);
    stage.remove()?;
    profile.remove()?;
    result
}
