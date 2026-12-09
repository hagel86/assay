# The .NET 8 SDK, pinned by its multi-arch manifest digest (linux/amd64 and
# linux/arm64, verified 2026-12-08).
FROM mcr.microsoft.com/dotnet/sdk@sha256:4f4992f8f302150e4adb5e78c324731e968493a30c0638985ba29cb42a858cd6

# What the grading container runs with: a host uid whose HOME is unreadable, no
# network, and a pid budget. The package cache is baked outside /root and /work;
# the writable paths point at /tmp, and no build server starts.
ENV NUGET_PACKAGES=/opt/nuget \
    DOTNET_CLI_HOME=/tmp/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER=1 \
    DOTNET_gcServer=0 \
    DOTNET_EnableDiagnostics=0

# The project as a restored template: the graded tree is copied over this at
# test time, so the offline build finds its package assets and never a network.
COPY project/ /opt/build/

RUN dotnet restore /opt/build/tests/Assay.Sample.Tests/Assay.Sample.Tests.csproj \
    && dotnet build-server shutdown \
    && mkdir -p /tmp/dotnet /opt/nuget \
    && chmod -R a+rX /opt/nuget \
    && chmod -R a+rwX /opt/build /tmp/dotnet

# Only after the restore: the template's NuGet.Config has no package source, so
# a restore that did run would stop instead of reaching the network.
COPY NuGet.Config /opt/build/NuGet.Config
