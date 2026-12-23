# Built from the repo root, because the pages use the app's own fonts:
#   docker build -f server/Dockerfile --build-arg GIT_COMMIT=$(git rev-parse --short HEAD) .
FROM docker.io/library/rust:1.98-alpine@sha256:7cc1c22d77d9432f7fe012a70e6d3e555af54c2a6832700ed7d553f1769ae89f AS build
RUN apk add --no-cache musl-dev
WORKDIR /src/server
COPY server/Cargo.toml server/Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo build --release --locked --bin treddy-sync
COPY kotlin/app/src/main/res/font /src/kotlin/app/src/main/res/font
COPY server/ ./
ARG GIT_COMMIT
RUN touch src/main.rs && GIT_COMMIT="${GIT_COMMIT:?set GIT_COMMIT}" cargo build --release --locked --bin treddy-sync

FROM scratch
COPY --from=build /src/server/target/release/treddy-sync /treddy-sync
USER 65532:65532
ENTRYPOINT ["/treddy-sync"]
