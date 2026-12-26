//! Nonblocking output control. The caller dispatches work to backend workers
//! and returns their events with the original session token.

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Output {
    Recording,
    Stream,
    VirtualCamera,
}

const OUTPUTS: [Output; 3] = [Output::Recording, Output::Stream, Output::VirtualCamera];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Failure {
    SourceLost,
    Backend,
    Finalization,
    Timeout,
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum State {
    #[default]
    Idle,
    Starting,
    Running,
    Reconnecting,
    Stopping,
    Failed(Failure),
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Session {
    output: Output,
    generation: u64,
}

impl Session {
    pub fn output(self) -> Output {
        self.output
    }
}

#[derive(Default)]
struct Slot {
    generation: u64,
    state: State,
    stop_reason: Option<Failure>,
}

#[derive(Default)]
pub struct Outputs {
    slots: [Slot; OUTPUTS.len()],
}

impl Outputs {
    pub fn state(&self, output: Output) -> State {
        self.slots[output as usize].state
    }

    /// Returns a token only when a new worker should start.
    pub fn start(&mut self, output: Output) -> Option<Session> {
        let slot = &mut self.slots[output as usize];
        if !matches!(slot.state, State::Idle | State::Failed(_)) {
            return None;
        }
        slot.generation = slot.generation.checked_add(1)?;
        slot.state = State::Starting;
        Some(Session {
            output,
            generation: slot.generation,
        })
    }

    fn current(&mut self, session: Session) -> Option<&mut Slot> {
        let slot = &mut self.slots[session.output as usize];
        (session.generation == slot.generation).then_some(slot)
    }

    pub fn ready(&mut self, session: Session) {
        if let Some(slot) = self.current(session)
            && matches!(slot.state, State::Starting | State::Reconnecting)
        {
            slot.state = State::Running;
        }
    }

    pub fn disconnected(&mut self, session: Session) {
        if session.output == Output::Stream
            && let Some(slot) = self.current(session)
            && slot.state == State::Running
        {
            slot.state = State::Reconnecting;
        }
    }

    /// Dispatch cancellation or drain exactly once for each returned token.
    pub fn stop(&mut self, output: Output) -> Option<Session> {
        let slot = &mut self.slots[output as usize];
        if !matches!(
            slot.state,
            State::Starting | State::Running | State::Reconnecting
        ) {
            return None;
        }
        slot.state = State::Stopping;
        Some(Session {
            output,
            generation: slot.generation,
        })
    }

    /// A failed source or sink must still release its resources.
    pub fn fail(&mut self, session: Session, reason: Failure) -> Option<Session> {
        self.current(session)?;
        self.stop(session.output)?;
        self.slots[session.output as usize].stop_reason = Some(reason);
        Some(session)
    }

    pub fn stop_all(&mut self) -> Vec<Session> {
        OUTPUTS
            .into_iter()
            .filter_map(|output| self.stop(output))
            .collect()
    }

    /// A failed drain takes precedence because the output may be incomplete.
    pub fn finished(&mut self, session: Session, result: Result<(), Failure>) {
        if let Some(slot) = self.current(session)
            && slot.state == State::Stopping
        {
            let failure = result.err().or(slot.stop_reason.take());
            slot.state = failure.map_or(State::Idle, State::Failed);
        }
    }

    /// Keep shared resources through the last worker's drain.
    pub fn needs_source(&self) -> bool {
        self.slots
            .iter()
            .any(|s| !matches!(s.state, State::Idle | State::Failed(_)))
    }
}
