# The Java sample task image: Maven 3.9 with Temurin 21 on Alpine, pinned by its
# multi-arch digest so amd64 runners and arm64 laptops build the same image.
FROM maven@sha256:308cba8b638ed7e4658cea3f8399066219466211c805f6d5728c3c9c7614661b

# The grading container runs as the host uid with no HOME and /root closed (0700), so
# everything the graded run needs is baked outside it: the dependency cache in /opt/m2
# (written only now, read at run time), Maven's config in /tmp.
#
# Maven asks Maven Central again while it refuses a request with 429, which an address many
# share is answered now and then: ten times, where Maven asks three and gives up half a minute
# in.
ENV MAVEN_CONFIG=/tmp/.m2 \
    MAVEN_OPTS="-Dmaven.repo.local=/opt/m2 -XX:ActiveProcessorCount=2 -Xmx512m -Daether.connector.http.retryHandler.count=10"

# The project to bake, and the wrapper properties in evidence for the pinned install:
# they pin the Maven distribution the build is held to.
WORKDIR /opt/project
COPY project/ /opt/project/
COPY .mvn/ /opt/project/.mvn/

# Bake every pinned dependency and plugin (pom.xml) into /opt/m2, one thread at a time.
# The two gets pin what Surefire resolves for its JUnit Platform provider at execution
# time, beyond the project's tree: the provider itself, whose graph holds the JUnit
# Platform jars at the provider's build-time versions, and the commons jar of that
# line as a second, explicit pin — the provider's POM does not name it, but the engine
# its graph declares does.
RUN mvn -B -T 1 -Dmaven.repo.local=/opt/m2 -Duser.home=/tmp \
        org.apache.maven.plugins:maven-dependency-plugin:3.7.1:go-offline \
        org.apache.maven.plugins:maven-dependency-plugin:3.7.1:resolve-plugins \
    && mvn -B -Dmaven.repo.local=/opt/m2 -Duser.home=/tmp \
        org.apache.maven.plugins:maven-dependency-plugin:3.7.1:get \
        -Dartifact=org.apache.maven.surefire:surefire-junit-platform:3.5.2 \
    && mvn -B -Dmaven.repo.local=/opt/m2 -Duser.home=/tmp \
        org.apache.maven.plugins:maven-dependency-plugin:3.7.1:get \
        -Dartifact=org.junit.platform:junit-platform-commons:1.9.3

# Prove the bake is complete: the full test lifecycle runs offline. The project carries
# no test sources here, so the task's tests are not in the image (they arrive as the
# task's test patch at grade time).
RUN mvn -B -o -T 1 -Dmaven.repo.local=/opt/m2 -Duser.home=/tmp -DforkCount=1 test

# The grading user reads /opt/m2; the bake's build output is not wanted in the image.
RUN chmod -R a+rX /opt/m2 && rm -rf /opt/project/target /tmp/.m2
