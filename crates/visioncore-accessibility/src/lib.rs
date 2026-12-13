#![forbid(unsafe_code)]

use serde::{Deserialize, Serialize};
use std::fmt;
use visioncore_common::Bounds;
use zbus::{
    blocking::{connection::Builder, Connection, Proxy},
    zvariant::OwnedObjectPath,
};

const AT_SPI_BUS_SERVICE: &str = "org.a11y.Bus";
const AT_SPI_BUS_PATH: &str = "/org/a11y/bus";
const AT_SPI_BUS_INTERFACE: &str = "org.a11y.Bus";
const AT_SPI_REGISTRY: &str = "org.a11y.atspi.Registry";
const AT_SPI_ROOT: &str = "/org/a11y/atspi/accessible/root";
const ACCESSIBLE_INTERFACE: &str = "org.a11y.atspi.Accessible";
const COMPONENT_INTERFACE: &str = "org.a11y.atspi.Component";
const MAX_ELEMENTS: usize = 4096;
const MAX_DEPTH: usize = 32;

#[derive(Debug)]
pub enum AtspiError {
    Dbus(String),
    InvalidLimit,
}

impl fmt::Display for AtspiError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Dbus(message) => write!(formatter, "AT-SPI D-Bus error: {message}"),
            Self::InvalidLimit => write!(formatter, "AT-SPI traversal limits are invalid"),
        }
    }
}

impl std::error::Error for AtspiError {}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AtspiApplication {
    pub name: Option<String>,
    pub service: String,
    pub object_path: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AtspiElement {
    pub application: Option<String>,
    pub service: String,
    pub object_path: String,
    pub role: String,
    pub name: Option<String>,
    pub bounds: Option<Bounds>,
    pub depth: usize,
    pub enabled: Option<bool>,
    pub focused: Option<bool>,
    pub selected: Option<bool>,
    pub visible: Option<bool>,
    pub sensitive: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AtspiIssue {
    pub service: String,
    pub object_path: String,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AtspiSnapshot {
    pub available: bool,
    pub applications: Vec<AtspiApplication>,
    pub elements: Vec<AtspiElement>,
    pub issues: Vec<AtspiIssue>,
    pub truncated: bool,
}

pub struct AtspiClient {
    connection: Connection,
}

impl AtspiClient {
    pub fn connect() -> Result<Self, AtspiError> {
        Ok(Self {
            connection: connect_to_accessibility_bus()?,
        })
    }

    pub fn reconnect(&mut self) -> Result<(), AtspiError> {
        self.connection = connect_to_accessibility_bus()?;
        Ok(())
    }

    pub fn snapshot(
        &self,
        max_elements: usize,
        max_depth: usize,
    ) -> Result<AtspiSnapshot, AtspiError> {
        if !(1..=MAX_ELEMENTS).contains(&max_elements) || max_depth > MAX_DEPTH {
            return Err(AtspiError::InvalidLimit);
        }

        let application_refs = self.children(AT_SPI_REGISTRY, AT_SPI_ROOT)?;
        let mut snapshot = AtspiSnapshot {
            available: true,
            applications: Vec::new(),
            elements: Vec::new(),
            issues: Vec::new(),
            truncated: false,
        };

        for (service, object_path) in application_refs {
            if snapshot.elements.len() >= max_elements {
                snapshot.truncated = true;
                break;
            }
            let path = object_path.to_string();
            let application = match self.read_application(&service, &path) {
                Ok(application) => application,
                Err(error) => {
                    snapshot.issues.push(AtspiIssue {
                        service,
                        object_path: path,
                        reason: error.to_string(),
                    });
                    continue;
                }
            };
            snapshot.applications.push(application.clone());
            self.walk(
                &service,
                &path,
                application.name.as_deref(),
                0,
                max_depth,
                max_elements,
                &mut snapshot,
            );
        }
        Ok(snapshot)
    }

    fn read_application(
        &self,
        service: &str,
        object_path: &str,
    ) -> Result<AtspiApplication, AtspiError> {
        let role = self.role_name(service, object_path)?;
        let name = if is_password_role(&role) {
            None
        } else {
            let value = self.name(service, object_path)?;
            (!value.is_empty()).then_some(value)
        };
        Ok(AtspiApplication {
            name,
            service: service.to_owned(),
            object_path: object_path.to_owned(),
        })
    }

    fn walk(
        &self,
        service: &str,
        object_path: &str,
        application: Option<&str>,
        depth: usize,
        max_depth: usize,
        max_elements: usize,
        snapshot: &mut AtspiSnapshot,
    ) {
        if snapshot.elements.len() >= max_elements {
            snapshot.truncated = true;
            return;
        }

        match self.read_element(service, object_path, application, depth) {
            Ok(element) => snapshot.elements.push(element),
            Err(error) => {
                snapshot.issues.push(AtspiIssue {
                    service: service.to_owned(),
                    object_path: object_path.to_owned(),
                    reason: error.to_string(),
                });
                return;
            }
        }
        if depth >= max_depth {
            match self.children(service, object_path) {
                Ok(children) if !children.is_empty() => snapshot.truncated = true,
                Ok(_) => {}
                Err(error) => snapshot.issues.push(AtspiIssue {
                    service: service.to_owned(),
                    object_path: object_path.to_owned(),
                    reason: error.to_string(),
                }),
            }
            return;
        }

        let children = match self.children(service, object_path) {
            Ok(children) => children,
            Err(error) => {
                snapshot.issues.push(AtspiIssue {
                    service: service.to_owned(),
                    object_path: object_path.to_owned(),
                    reason: error.to_string(),
                });
                return;
            }
        };
        for (child_service, child_path) in children {
            if snapshot.elements.len() >= max_elements {
                snapshot.truncated = true;
                return;
            }
            self.walk(
                &child_service,
                child_path.as_str(),
                application,
                depth + 1,
                max_depth,
                max_elements,
                snapshot,
            );
        }
    }

    fn read_element(
        &self,
        service: &str,
        object_path: &str,
        application: Option<&str>,
        depth: usize,
    ) -> Result<AtspiElement, AtspiError> {
        let role = self.role_name(service, object_path)?;
        let sensitive = is_password_role(&role);
        let name = if sensitive {
            None
        } else {
            let value = self.name(service, object_path)?;
            (!value.is_empty()).then_some(value)
        };
        let states = self.states(service, object_path)?;
        let bounds = self.bounds(service, object_path)?;

        Ok(AtspiElement {
            application: application.map(str::to_owned),
            service: service.to_owned(),
            object_path: object_path.to_owned(),
            role,
            name,
            bounds,
            depth,
            enabled: state(&states, 8),
            focused: state(&states, 12),
            selected: state(&states, 23),
            visible: state(&states, 30),
            sensitive,
        })
    }

    fn children(
        &self,
        service: &str,
        object_path: &str,
    ) -> Result<Vec<(String, OwnedObjectPath)>, AtspiError> {
        let proxy = self.accessible_proxy(service, object_path)?;
        proxy
            .call("GetChildren", &())
            .map_err(|error| AtspiError::Dbus(error.to_string()))
    }

    fn name(&self, service: &str, object_path: &str) -> Result<String, AtspiError> {
        self.accessible_proxy(service, object_path)?
            .get_property("Name")
            .map_err(|error| AtspiError::Dbus(error.to_string()))
    }

    fn role_name(&self, service: &str, object_path: &str) -> Result<String, AtspiError> {
        self.accessible_proxy(service, object_path)?
            .call("GetRoleName", &())
            .map_err(|error| AtspiError::Dbus(error.to_string()))
    }

    fn states(&self, service: &str, object_path: &str) -> Result<Vec<u32>, AtspiError> {
        self.accessible_proxy(service, object_path)?
            .call("GetState", &())
            .map_err(|error| AtspiError::Dbus(error.to_string()))
    }

    fn bounds(&self, service: &str, object_path: &str) -> Result<Option<Bounds>, AtspiError> {
        let accessible = self.accessible_proxy(service, object_path)?;
        let interfaces: Vec<String> = accessible
            .call("GetInterfaces", &())
            .map_err(|error| AtspiError::Dbus(error.to_string()))?;
        if !interfaces.iter().any(|name| name == COMPONENT_INTERFACE) {
            return Ok(None);
        }
        let component = Proxy::new(
            &self.connection,
            service,
            object_path,
            COMPONENT_INTERFACE,
        )
        .map_err(|error| AtspiError::Dbus(error.to_string()))?;
        let (x, y, width, height): (i32, i32, i32, i32) = component
            .call("GetExtents", &(0_u32,))
            .map_err(|error| AtspiError::Dbus(error.to_string()))?;
        if width <= 0 || height <= 0 {
            return Ok(None);
        }
        let (Ok(width), Ok(height)) = (u32::try_from(width), u32::try_from(height)) else {
            return Ok(None);
        };
        Ok(Some(Bounds {
            x,
            y,
            width,
            height,
        }))
    }

    fn accessible_proxy<'a>(
        &'a self,
        service: &'a str,
        object_path: &'a str,
    ) -> Result<Proxy<'a>, AtspiError> {
        Proxy::new(
            &self.connection,
            service,
            object_path,
            ACCESSIBLE_INTERFACE,
        )
        .map_err(|error| AtspiError::Dbus(error.to_string()))
    }
}

fn connect_to_accessibility_bus() -> Result<Connection, AtspiError> {
    let session = Connection::session().map_err(|error| AtspiError::Dbus(error.to_string()))?;
    let reply = session
        .call_method(
            Some(AT_SPI_BUS_SERVICE),
            AT_SPI_BUS_PATH,
            Some(AT_SPI_BUS_INTERFACE),
            "GetAddress",
            &(),
        )
        .map_err(|error| AtspiError::Dbus(error.to_string()))?;
    let address: String = reply
        .body()
        .deserialize()
        .map_err(|error| AtspiError::Dbus(error.to_string()))?;
    Builder::address(address.as_str())
        .map_err(|error| AtspiError::Dbus(error.to_string()))?
        .build()
        .map_err(|error| AtspiError::Dbus(error.to_string()))
}

fn state(states: &[u32], index: usize) -> Option<bool> {
    states
        .get(index / 32)
        .map(|word| word & (1_u32 << (index % 32)) != 0)
}

fn is_password_role(role: &str) -> bool {
    role.to_ascii_lowercase().contains("password")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn password_roles_are_marked_sensitive() {
        assert!(is_password_role("password text"));
        assert!(!is_password_role("text"));
    }

    #[test]
    fn decodes_accessibility_state_bitset() {
        assert_eq!(state(&[1 << 8], 8), Some(true));
        assert_eq!(state(&[1 << 30], 30), Some(true));
        assert_eq!(state(&[], 8), None);
    }

    #[test]
    fn reads_current_atspi_tree_without_printing_accessible_text() {
        let client = AtspiClient::connect().expect("AT-SPI bus must be reachable");
        let snapshot = client.snapshot(800, 6).expect("AT-SPI snapshot must succeed");
        assert!(snapshot.available);
        assert!(
            !snapshot.applications.is_empty(),
            "AT-SPI returned no readable applications: {:?}",
            snapshot.issues
        );
        let application_names = snapshot
            .applications
            .iter()
            .filter_map(|application| application.name.as_deref())
            .map(str::to_ascii_lowercase)
            .collect::<Vec<_>>();
        let has_browser = application_names.iter().any(|name| {
            ["firefox", "chromium", "chrome", "browser"]
                .iter()
                .any(|candidate| name.contains(candidate))
        });
        let has_file_manager = application_names
            .iter()
            .any(|name| ["thunar", "nautilus", "dolphin"].iter().any(|item| name.contains(item)));
        let has_text_editor = application_names.iter().any(|name| {
            ["mousepad", "gedit", "leafpad", "text editor"]
                .iter()
                .any(|candidate| name.contains(candidate))
        });
        println!(
            "P3_ATSPI_EVIDENCE applications={} elements={} issues={} truncated={} browser={} file_manager={} text_editor={}",
            snapshot.applications.len(),
            snapshot.elements.len(),
            snapshot.issues.len(),
            snapshot.truncated,
            has_browser,
            has_file_manager,
            has_text_editor
        );
        let mut reconnected_client = AtspiClient::connect().expect("reconnect must succeed");
        reconnected_client
            .reconnect()
            .expect("explicit reconnect must succeed");
    }

    #[test]
    fn rejects_unbounded_traversal_limits() {
        let client = AtspiClient::connect().expect("AT-SPI bus must be reachable");
        assert!(matches!(
            client.snapshot(MAX_ELEMENTS + 1, 1),
            Err(AtspiError::InvalidLimit)
        ));
    }
}
